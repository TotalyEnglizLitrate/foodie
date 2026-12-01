from __future__ import annotations

import asyncio
import difflib
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from PIL import Image as PILImage
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, Checkbox, DataTable, Footer, Header, Input, Select, Static

from foodie.auth import authenticate_interactive
from foodie.customize import CartLine
from foodie.models import Address, MenuItem, OrderStatus, Restaurant
from foodie.notify import make_notifier, send_order_update
from foodie.providers.base import BaseProvider
from foodie.providers.swiggy import SwiggyProvider
from foodie.providers.zomato import ZomatoProvider
from foodie.tui_busy import Busy
from foodie.tui_cart import AddItemModal, CartScreen, CartState, ProviderContext
from foodie.tui_grid import (
    MenuCard,
    MenuGrid,
    fetch_photos,
    graphics_protocol,
    photo_rows,
    photo_url,
    prune_photo_cache,
)
from foodie.tui_track import TERMINAL, TITLES, OrdersScreen

logger = logging.getLogger(__name__)


@dataclass
class RestaurantPair:
    swiggy: Restaurant | None
    zomato: Restaurant | None
    score: float


def _normalise(value: str) -> str:
    value = value.casefold().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def _location(restaurant: Restaurant) -> str:
    raw = restaurant.raw
    parts: list[str] = []
    for key in ("locality", "area", "address", "location", "locality_verbose",
                "areaName", "area_name", "city"):
        value = raw.get(key)
        if isinstance(value, dict):
            value = value.get("name") or value.get("title") or value.get("address")
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return _normalise(" ".join(parts))


# Both providers measure distance from the same address, so one branch reports
# nearly the same distance on both sides.
DISTANCE_TOLERANCE_KM = 1.0


def _same_branch(left: Restaurant, right: Restaurant, loc_score: float) -> bool:
    """Whether the listings agree on where they are, and nothing contradicts it.

    Branches of one chain share a name, so the name alone is not evidence.
    Distance from the user's address is the signal both providers share; the
    area text is used too when both sides have it.
    """
    left_loc, right_loc = _location(left), _location(right)
    areas_known = bool(left_loc and right_loc)
    distances_known = left.distance_km is not None and right.distance_km is not None
    distances_close = distances_known and abs(left.distance_km - right.distance_km) <= DISTANCE_TOLERANCE_KM
    if distances_known and not distances_close:
        return False
    if areas_known and loc_score < 0.5:
        return False
    return distances_close or (areas_known and loc_score >= 0.5)


def pair_restaurants(
    swiggy: list[Restaurant], zomato: list[Restaurant]
) -> list[RestaurantPair]:
    """Pair likely same restaurants: the name must match and the branch must agree."""
    candidates: list[tuple[float, int, int]] = []
    for i, left in enumerate(swiggy):
        left_name = _normalise(left.name)
        for j, right in enumerate(zomato):
            right_name = _normalise(right.name)
            name_score = difflib.SequenceMatcher(None, left_name, right_name).ratio()
            if name_score < 0.62:
                continue
            left_loc, right_loc = _location(left), _location(right)
            loc_score = (
                difflib.SequenceMatcher(None, left_loc, right_loc).ratio()
                if left_loc and right_loc else 0.0
            )
            if not _same_branch(left, right, loc_score):
                continue
            score = name_score * 0.85 + loc_score * 0.15
            candidates.append((score, i, j))

    used_s: set[int] = set()
    used_z: set[int] = set()
    pairs: list[RestaurantPair] = []
    for score, i, j in sorted(candidates, reverse=True):
        if i not in used_s and j not in used_z:
            used_s.add(i)
            used_z.add(j)
            pairs.append(RestaurantPair(swiggy[i], zomato[j], score))
    pairs.extend(RestaurantPair(item, None, 0.0) for i, item in enumerate(swiggy) if i not in used_s)
    pairs.extend(RestaurantPair(None, item, 0.0) for j, item in enumerate(zomato) if j not in used_z)
    return sorted(pairs, key=lambda pair: (
        -(pair.score), (pair.swiggy or pair.zomato).name.casefold()
    ))


def _price(value: float | None) -> str:
    return f"₹{value:,.0f}" if value is not None else "—"


def _eta(restaurant: Restaurant | None) -> str:
    minutes = restaurant.delivery_time_mins if restaurant is not None else None
    return f"{minutes} min" if minutes is not None else "—"


STARTUP_MESSAGE = "Starting Foodie — checking your Swiggy and Zomato sessions…"
ORDER_POLL_SECONDS = 120.0  # Order-level polling when nothing is in progress.
ACTIVE_ORDER_POLL_SECONDS = 45.0  # Matches Swiggy's own pollIntervalSec for live orders.


def describe(exc: BaseException) -> str:
    """An error message that is never empty (e.g. httpx.ConnectError has no text)."""
    return str(exc) or f"{type(exc).__name__} (could not reach the server)"


@dataclass
class ProviderState:
    """A provider's login state and saved addresses, fetched ahead of the screen."""

    authed: bool = False
    addresses: list[Address] = field(default_factory=list)
    error: str | None = None


async def fetch_provider(provider: BaseProvider) -> ProviderState:
    logger.debug("Fetching session and addresses for %s", provider.display_name)
    try:
        authed = await provider.is_authenticated()
    except Exception as exc:
        logger.warning("fetch_provider failed: %s", exc, exc_info=True)
        return ProviderState(error=f"{provider.display_name}: {describe(exc)}")
    if not authed:
        logger.info("%s: not authenticated", provider.display_name)
        return ProviderState()
    try:
        addresses = await provider.get_addresses()
        logger.info("%s: authenticated, %d saved address(es)", provider.display_name, len(addresses))
        return ProviderState(True, addresses)
    except PermissionError as exc:
        # The session lapsed between the check and the call, so it is not logged in any more.
        logger.info("%s: session expired while loading addresses", provider.display_name)
        return ProviderState(error=f"{provider.display_name}: {describe(exc)}")
    except Exception as exc:
        logger.warning("fetch_provider failed: %s", exc, exc_info=True)
        return ProviderState(True, error=f"{provider.display_name}: {describe(exc)}")


class SplashScreen(Screen[None]):
    """A blank screen for the loading popup to sit on while the app starts."""


def _address_label(address: Address) -> str:
    location = address.formatted_address or address.label or address.id
    return f"{address.label}: {location}"


def pair_menu_items(swiggy_menu: list, zomato_menu: list) -> list[tuple[str, object | None, object | None, float]]:
    candidates: list[tuple[float, int, int]] = []
    for i, left in enumerate(swiggy_menu):
        for j, right in enumerate(zomato_menu):
            a, b = _normalise(left.name), _normalise(right.name)
            score = difflib.SequenceMatcher(None, a, b).ratio()
            if a and b and score >= 0.68:
                candidates.append((score, i, j))
    used_s: set[int] = set()
    used_z: set[int] = set()
    rows: list[tuple[str, object | None, object | None, float]] = []
    for score, i, j in sorted(candidates, reverse=True):
        if i not in used_s and j not in used_z:
            left, right = swiggy_menu[i], zomato_menu[j]
            rows.append((left.category or right.category or "", left, right, score))
            used_s.add(i); used_z.add(j)
    rows.extend((item.category or "", item, None, 0.0) for i, item in enumerate(swiggy_menu) if i not in used_s)
    rows.extend((item.category or "", None, item, 0.0) for j, item in enumerate(zomato_menu) if j not in used_z)
    return sorted(rows, key=lambda row: (row[0].casefold(), (row[1] or row[2]).name.casefold()))



def _cost_for_two(pair: RestaurantPair) -> float | None:
    """Zomato supplies no cost for two, so the shared column uses Swiggy's value."""
    for restaurant in (pair.swiggy, pair.zomato):
        if restaurant is not None and restaurant.cost_for_two is not None:
            return restaurant.cost_for_two
    return None


class RestaurantsScreen(Screen[None]):
    CSS = """
    #search-row { height: 3; }
    #query { width: 1fr; }
    #search { width: 16; }
    #open-only { width: auto; margin: 0 0 0 1; }
    #auth-row { height: 3; padding: 0 4; }
    #auth-row Button { width: 1fr; }
    #auth-swiggy { margin: 0 4 0 0; }
    #addresses { height: 3; }
    #swiggy-address, #zomato-address { width: 1fr; }
    #status { height: 2; padding: 0 1; }
    #results { height: 1fr; }
    """

    BINDINGS = [
        Binding("slash", "focus_query", "Focus search"),
        ("q", "app.quit", "Quit"),
    ]

    def __init__(self, preloaded: dict[str, ProviderState] | None = None) -> None:
        super().__init__()
        self.pairs: list[RestaurantPair] = []
        self.preloaded = preloaded
        # The login state each auth button was last labelled with, keyed by provider.
        self.logged_in: dict[str, bool] = {}

    @property
    def foodie(self) -> "FoodieTui":
        return self.app  # type: ignore[return-value]

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="search-row"):
            yield Input(placeholder="Restaurant name or cuisine…", id="query")
            yield Button("Search both", id="search", variant="primary")
            yield Checkbox("Open only", value=True, id="open-only")
        with Horizontal(id="auth-row"):
            yield Button("Swiggy: checking…", id="auth-swiggy", disabled=True)
            yield Button("Zomato: checking…", id="auth-zomato", disabled=True)
        with Horizontal(id="addresses"):
            yield Select([], prompt="Swiggy delivery address", id="swiggy-address", allow_blank=True)
            yield Select([], prompt="Zomato delivery address", id="zomato-address", allow_blank=True)
        yield Static("Loading saved delivery addresses…", id="status")
        table = DataTable(id="results")
        table.cursor_type = "row"
        table.add_columns(
            "Swiggy restaurant", "Swiggy ETA", "Zomato restaurant", "Zomato ETA", "Cost for two", "Match"
        )
        yield table
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#results", DataTable).focus()
        if self.preloaded is not None:
            # The app fetched sessions and addresses behind the loading popup.
            self.show_load_result(
                [self.apply_provider(k, s) for k, s in self.preloaded.items()]
            )
        else:
            await self.load_addresses()

    def _provider(self, key: str) -> BaseProvider:
        return getattr(self.foodie, key)

    async def load_addresses(self) -> None:
        async with self.foodie.busy("Loading your saved delivery addresses…"):
            results = await asyncio.gather(
                self.load_provider("swiggy"), self.load_provider("zomato")
            )
        self.show_load_result(list(results))

    def show_load_result(self, results: list[str | None]) -> None:
        errors = [e for e in results if e]
        self.query_one("#status", Static).update(
            " · ".join(errors) if errors
            else "Addresses loaded. Search, then press Enter on a row to open its menu."
        )

    async def load_provider(self, key: str) -> str | None:
        """Refresh a provider's auth button and address list; returns an error message."""
        return self.apply_provider(key, await fetch_provider(self._provider(key)))

    def style_auth_button(self, key: str, authed: bool) -> None:
        """Label a provider's auth button for the session state: log out when authed, else log in."""
        provider = self._provider(key)
        self.logged_in[key] = authed
        button = self.query_one(f"#auth-{key}", Button)
        button.label = f"{provider.display_name}: log out" if authed else f"{provider.display_name}: log in"
        button.variant = "success" if authed else "warning"
        button.disabled = False

    async def sync_auth_button(self, key: str) -> None:
        """Re-check a provider's session after a call found it expired, so the button offers log in."""
        try:
            authed = await self._provider(key).is_authenticated()
        except Exception as exc:
            logger.warning("sync_auth_button failed: %s", exc, exc_info=True)
            authed = False
        self.style_auth_button(key, authed)

    def apply_provider(self, key: str, state: ProviderState) -> str | None:
        """Show a provider's state in the UI; returns an error message, if any."""
        provider = self._provider(key)
        self.style_auth_button(key, state.authed)
        select = self.query_one(f"#{key}-address", Select)
        if not state.authed:
            select.set_options([])
            return state.error or f"{provider.display_name} is not authenticated — press its log in button"
        if state.error:
            return state.error
        addresses = state.addresses
        select.set_options(((_address_label(a), a.id) for a in addresses))
        self.foodie.address_labels.update({a.id: _address_label(a) for a in addresses})
        if addresses:
            select.value = addresses[0].id
            self.foodie.address_ids[key] = addresses[0].id
            return None
        return f"{provider.display_name}: no saved addresses"

    @on(Button.Pressed, "#auth-swiggy, #auth-zomato")
    async def auth_pressed(self, event: Button.Pressed) -> None:
        key = (event.button.id or "").removeprefix("auth-")
        provider = self._provider(key)
        status = self.query_one("#status", Static)
        event.button.disabled = True
        logger.info("Auth button pressed for %s", provider.display_name)
        try:
            # Act on the state the label shows. Re-checking here would refresh an expired
            # token, and a failed refresh would start a login instead of the logout the label asks for.
            if self.logged_in.get(key, False):
                await provider.logout()
                status.update(f"Logged out of {provider.display_name}.")
            else:
                ok = await authenticate_interactive(provider, log=status.update)
                if not ok:
                    return
            async with self.foodie.busy(f"Loading {provider.display_name} addresses…"):
                error = await self.load_provider(key)
            status.update(error or f"{provider.display_name} ready.")
        except Exception as exc:
            logger.warning("auth_pressed failed: %s", exc, exc_info=True)
            status.update(f"{provider.display_name} auth failed: {exc}")
        finally:
            event.button.disabled = False

    @on(Button.Pressed, "#search")
    async def search_pressed(self) -> None:
        await self.action_search()

    @on(Input.Submitted, "#query")
    async def query_submitted(self) -> None:
        await self.action_search()

    def _addresses(self) -> tuple[str, str] | None:
        s_address = self.query_one("#swiggy-address", Select).value
        z_address = self.query_one("#zomato-address", Select).value
        if s_address is Select.BLANK or z_address is Select.BLANK:
            return None
        self.foodie.address_ids.update(swiggy=str(s_address), zomato=str(z_address))
        return str(s_address), str(z_address)

    def action_focus_query(self) -> None:
        self.query_one("#query", Input).focus()

    async def action_search(self) -> None:
        status = self.query_one("#status", Static)
        query = self.query_one("#query", Input).value.strip()
        if not query:
            status.update("Enter a restaurant name or cuisine to search.")
            return
        addresses = self._addresses()
        if addresses is None:
            status.update("Choose a saved delivery address for both providers.")
            return
        button = self.query_one("#search", Button)
        button.disabled = True
        logger.info("Searching for %r (addresses %s)", query, addresses)
        status.update("Searching Swiggy and Zomato…")
        try:
            async with self.foodie.busy(f"Searching Swiggy and Zomato for “{query}”…"):
                results = await asyncio.gather(
                    self.foodie.swiggy.search_restaurants(query, addresses[0]),
                    self.foodie.zomato.search_restaurants(query, addresses[1]),
                    return_exceptions=True,
                )
            errors = [
                f"{name}: {describe(result)}"
                for name, result in zip(("Swiggy", "Zomato"), results)
                if isinstance(result, Exception)
            ]
            for key, result in zip(("swiggy", "zomato"), results):
                if isinstance(result, PermissionError):
                    await self.sync_auth_button(key)
            swiggy = results[0] if isinstance(results[0], list) else []
            zomato = results[1] if isinstance(results[1], list) else []
            if self.query_one("#open-only", Checkbox).value:
                swiggy = [r for r in swiggy if r.is_open]
                zomato = [r for r in zomato if r.is_open]
            self.pairs = pair_restaurants(swiggy, zomato)
            logger.info("Search %r: %d Swiggy, %d Zomato, %d pairs", query, len(swiggy), len(zomato), len(self.pairs))
            for result_error in errors:
                logger.warning("Search %r: %s", query, result_error)
            table = self.query_one("#results", DataTable)
            table.clear()
            for pair in self.pairs:
                s, z = pair.swiggy, pair.zomato
                table.add_row(
                    s.name if s else "—",
                    _eta(s),
                    z.name if z else "—",
                    _eta(z),
                    _price(_cost_for_two(pair)),
                    f"{pair.score:.0%}" if s and z else "—",
                )
            matches = sum(p.swiggy is not None and p.zomato is not None for p in self.pairs)
            summary = f"{len(swiggy)} Swiggy · {len(zomato)} Zomato · {matches} likely matches"
            if errors:
                summary += " | " + " | ".join(errors)
            status.update(summary)
            table.focus()
        except Exception as exc:
            logger.warning("action_search failed: %s", exc, exc_info=True)
            status.update(f"Search failed: {exc}")
        finally:
            button.disabled = False

    @on(DataTable.RowSelected, "#results")
    def open_menu(self, event: DataTable.RowSelected) -> None:
        addresses = self._addresses()
        if addresses is None or not 0 <= event.cursor_row < len(self.pairs):
            return
        self.app.push_screen(MenuScreen(self.pairs[event.cursor_row], *addresses))


def _prices(row: tuple[MenuItem | None, MenuItem | None]) -> str:
    return " · ".join(
        f"{provider} {_price(item.price)}"
        for provider, item in zip(("Swiggy", "Zomato"), row)
        if item is not None
    )


class MenuScreen(Screen[None]):
    CSS = """
    #menu-row { height: 3; }
    #menu-query { width: 1fr; }
    #veg-only, #non-veg-only { width: auto; margin: 0 0 0 1; }
    #menu-status { height: 2; padding: 0 1; }
    #menu-results { height: 1fr; }
    #menu-grid { height: 1fr; display: none; }
    """

    BINDINGS = [
        ("escape", "app.pop_screen", "Back"),
        Binding("g", "toggle_grid", "Grid view"),
        Binding("slash", "focus_filter", "Focus search"),
    ]

    def __init__(self, pair: RestaurantPair, swiggy_address: str, zomato_address: str) -> None:
        super().__init__()
        self.pair = pair
        self.swiggy_address = swiggy_address
        self.zomato_address = zomato_address
        self.menu_items: list[tuple[str, object | None, object | None, float]] = []
        self._rows: dict[str, tuple[MenuItem | None, MenuItem | None]] = {}
        self.menu_errors: list[str] = []
        self.grid_view = False

    @property
    def foodie(self) -> "FoodieTui":
        return self.app  # type: ignore[return-value]

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="menu-row"):
            yield Input(placeholder="Filter menu…", id="menu-query")
            yield Checkbox("Veg only", id="veg-only")
            yield Checkbox("Non-veg only", id="non-veg-only")
        yield Static("Loading menus…", id="menu-status")
        table = DataTable(id="menu-results")
        table.cursor_type = "row"
        table.add_columns("Swiggy item", "Swiggy price", "Zomato item", "Zomato price", "Match")
        yield table
        yield MenuGrid(id="menu-grid")
        yield Footer()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "toggle_grid":
            return self.foodie.graphics_protocol is not None
        return super().check_action(action, parameters)

    async def on_mount(self) -> None:
        pair = self.pair
        self.sub_title = (pair.swiggy or pair.zomato).name
        self.query_one("#menu-results", DataTable).focus()

        async def fetch(provider: BaseProvider, restaurant: Restaurant | None, address: str) -> list:
            if restaurant is None:
                return []
            return await provider.get_menu(restaurant.id, address)

        async with self.foodie.busy(f"Loading the menu for {(pair.swiggy or pair.zomato).name}…"):
            results = await asyncio.gather(
                fetch(self.foodie.swiggy, pair.swiggy, self.swiggy_address),
                fetch(self.foodie.zomato, pair.zomato, self.zomato_address),
                return_exceptions=True,
            )
        restaurants = next((s for s in self.app.screen_stack if isinstance(s, RestaurantsScreen)), None)
        for key, result in zip(("swiggy", "zomato"), results):
            if isinstance(result, PermissionError) and restaurants is not None:
                await restaurants.sync_auth_button(key)
        swiggy_menu = results[0] if isinstance(results[0], list) else []
        zomato_menu = results[1] if isinstance(results[1], list) else []
        errors = [
            f"{'Swiggy' if i == 0 else 'Zomato'} menu: {describe(r)}"
            for i, r in enumerate(results)
            if isinstance(r, Exception)
        ]
        self.menu_items = pair_menu_items(swiggy_menu, zomato_menu)
        self.menu_errors = errors
        await self.render_menu()
        self._prefetch_photos()

    @on(Input.Changed, "#menu-query")
    async def menu_filter_changed(self) -> None:
        await self.render_menu()

    @on(Checkbox.Changed, "#veg-only, #non-veg-only")
    async def diet_filter_changed(self, event: Checkbox.Changed) -> None:
        # The two diet filters are mutually exclusive.
        if event.value:
            other = "#non-veg-only" if event.checkbox.id == "veg-only" else "#veg-only"
            self.query_one(other, Checkbox).value = False
        await self.render_menu()

    def _visible_rows(self, query: str) -> Iterator[tuple[int, tuple[str, object | None, object | None, float]]]:
        veg_only = self.query_one("#veg-only", Checkbox).value
        non_veg_only = self.query_one("#non-veg-only", Checkbox).value
        for n, row in enumerate(self.menu_items):
            category, swiggy_item, zomato_item, _ = row
            items = [item for item in (swiggy_item, zomato_item) if item]
            names = " ".join(item.name for item in items)
            if veg_only and not all(item.is_veg for item in items):
                continue
            if non_veg_only and any(item.is_veg for item in items):
                continue
            if not query or query in _normalise(names + " " + category):
                yield n, row

    async def render_menu(self) -> None:
        query = _normalise(self.query_one("#menu-query", Input).value)
        table = self.query_one("#menu-results", DataTable)
        table.clear()
        self._rows.clear()
        current: str | None = None
        visible = list(self._visible_rows(query))
        for n, (category, swiggy_item, zomato_item, score) in visible:
            if category != current:
                current = category
                table.add_row(Text(category or "Uncategorised", style="bold"), "", "", "", "", key=f"h{n}")
            self._rows[f"i{n}"] = (swiggy_item, zomato_item)
            table.add_row(
                swiggy_item.name if swiggy_item else "—",
                _price(swiggy_item.price) if swiggy_item else "—",
                zomato_item.name if zomato_item else "—",
                _price(zomato_item.price) if zomato_item else "—",
                f"{score:.0%}" if swiggy_item and zomato_item else "Unmatched",
                key=f"i{n}",
            )
        self._update_status([row for _, row in visible])
        if self.grid_view:
            await self._render_grid(query)

    def _update_status(self, rows: list[tuple[str, object | None, object | None, float]]) -> None:
        swiggy = sum(1 for _, swiggy_item, _, _ in rows if swiggy_item)
        zomato = sum(1 for _, _, zomato_item, _ in rows if zomato_item)
        veg = (
            " (veg only)" if self.query_one("#veg-only", Checkbox).value
            else " (non-veg only)" if self.query_one("#non-veg-only", Checkbox).value
            else ""
        )
        summary = f"{swiggy} Swiggy items · {zomato} Zomato items{veg}"
        if self.menu_errors:
            summary += " | " + " | ".join(self.menu_errors)
        self.query_one("#menu-status", Static).update(summary)

    def _menu_photo_urls(self) -> set[str]:
        return {
            url for _, swiggy_item, zomato_item, _ in self.menu_items
            if (url := photo_url((swiggy_item, zomato_item))) is not None
        }

    def _photo_rows(self) -> int:
        """Photo height for this menu's cards, sized to the photos already downloaded."""
        photos = self.foodie.photos
        return photo_rows(
            image.width / image.height
            for url in self._menu_photo_urls()
            if (image := photos.get(url)) is not None
        )

    async def _render_grid(self, query: str) -> None:
        cards: list[MenuCard] = []
        rows = self._photo_rows()
        for _, (_, swiggy_item, zomato_item, _) in self._visible_rows(query):
            row = (swiggy_item, zomato_item)
            card = MenuCard(
                row,
                (swiggy_item or zomato_item).name,
                _prices(row),
                rows,
            )
            if card.photo_url in self.foodie.photos:
                card.set_photo(self.foodie.photos[card.photo_url])
            cards.append(card)
        await self.query_one("#menu-grid", MenuGrid).set_cards(cards)

    def _prefetch_photos(self) -> None:
        """Download this menu's photos in the background, so the grid opens without waiting."""
        if self.foodie.graphics_protocol:
            # An app-level worker outlives this screen, so a menu left mid-download still caches.
            self.foodie.run_worker(self._load_photos(), group="photos")

    async def _load_photos(self) -> None:
        photos = self.foodie.photos
        missing = self._menu_photo_urls() - photos.keys()
        if not missing:
            return
        def arrived(url: str, photo: PILImage.Image | None) -> None:
            photos[url] = photo
            if self.is_attached and self.grid_view:
                for card in self.query_one("#menu-grid", MenuGrid).cards:
                    if card.photo_url == url:
                        card.set_photo(photo)

        await fetch_photos(missing, on_photo=arrived)
        if self.is_attached and self.grid_view:
            # Resize once for the whole batch, so cards don't jump as each photo lands.
            rows = self._photo_rows()
            for card in self.query_one("#menu-grid", MenuGrid).cards:
                card.set_photo_rows(rows)

    def action_focus_filter(self) -> None:
        self.query_one("#menu-query", Input).focus()

    async def action_toggle_grid(self) -> None:
        self.grid_view = not self.grid_view
        table = self.query_one("#menu-results", DataTable)
        grid = self.query_one("#menu-grid", MenuGrid)
        table.display = not self.grid_view
        grid.display = self.grid_view
        if self.grid_view:
            await self.render_menu()
            grid.focus()
        else:
            table.focus()

    @on(MenuGrid.Selected)
    def grid_selected(self, event: MenuGrid.Selected) -> None:
        self._add(event.row)

    @on(DataTable.RowSelected, "#menu-results")
    def add_selected(self, event: DataTable.RowSelected) -> None:
        items = self._rows.get(event.row_key.value or "")
        if items is None:
            return
        self._add(items)

    def _add(self, items: tuple[MenuItem | None, MenuItem | None]) -> None:
        pair = self.pair
        contexts: dict[str, ProviderContext] = {}
        addresses = {"swiggy": self.swiggy_address, "zomato": self.zomato_address}
        restaurants = {"swiggy": pair.swiggy, "zomato": pair.zomato}
        for key, item in zip(("swiggy", "zomato"), items):
            restaurant = restaurants[key]
            if item is not None and restaurant is not None and item.in_stock:
                contexts[key] = ProviderContext(item, restaurant.id, addresses[key])
        if not contexts:
            self.notify("That item is out of stock.", severity="warning")
            return
        name = (items[0] or items[1]).name
        self.app.push_screen(AddItemModal(name, contexts), self._added)

    def _added(self, line: CartLine | None) -> None:
        if line is None:
            return
        cart = self.foodie.cart
        restaurants = {
            k: r for k, r in (("swiggy", self.pair.swiggy), ("zomato", self.pair.zomato)) if r
        }
        cart.start(
            (self.pair.swiggy or self.pair.zomato).name,
            restaurants,
            {"swiggy": self.swiggy_address, "zomato": self.zomato_address},
        )
        if not cart.covering([*cart.lines, line]):
            self.notify(
                "No single provider offers every item in your cart, so this wasn't added.",
                severity="warning",
            )
            return
        cart.lines.append(line)
        providers = " + ".join(k.title() for k in line.entries)
        self.notify(f"Added {line.quantity} × {line.name} ({providers}). Press c to view the cart.")


class FoodieTui(App[None]):
    TITLE = "Foodie — Swiggy × Zomato"
    BINDINGS = [("c", "cart", "Cart"), ("o", "orders", "Orders")]

    def __init__(self) -> None:
        super().__init__()
        self.swiggy = SwiggyProvider()
        self.zomato = ZomatoProvider()
        self.providers: dict[str, BaseProvider] = {"swiggy": self.swiggy, "zomato": self.zomato}
        self.cart = CartState()
        self.address_labels: dict[str, str] = {}
        self.address_ids: dict[str, str] = {}
        self.busy = Busy(self)
        # "tgp" or None; set in main(), before Textual owns the terminal.
        self.graphics_protocol: str | None = None
        self.photos: dict[str, PILImage.Image | None] = {}  # shared by every menu visited
        self.notifier = make_notifier()

    async def address_id(self, key: str) -> str | None:
        known = self.address_ids.get(key)
        if known:
            return known
        addresses = await self.providers[key].get_addresses()
        return addresses[0].id if addresses else None

    async def _watch_orders(self) -> None:
        """Notify when an order's status changes. A provider's first successful poll only records."""
        statuses: dict[tuple[str, str], OrderStatus] = {}
        seeded: set[str] = set()
        while True:
            for key, provider in self.providers.items():
                try:
                    orders = await provider.get_orders(await self.address_id(key))
                except Exception as exc:
                    logger.debug("Order poll skipped for %s: %s", key, exc)
                    continue
                for order in orders:
                    seen = (key, order.order_id)
                    if key in seeded and statuses.get(seen) != order.status:
                        await send_order_update(
                            self.notifier, TITLES[key], order.restaurant_name, order.status
                        )
                    statuses[seen] = order.status
                seeded.add(key)
            active = any(status not in TERMINAL for status in statuses.values())
            await asyncio.sleep(ACTIVE_ORDER_POLL_SECONDS if active else ORDER_POLL_SECONDS)

    def action_orders(self) -> None:
        if not isinstance(self.screen, OrdersScreen):
            self.push_screen(OrdersScreen())

    def action_cart(self) -> None:
        if isinstance(self.screen, CartScreen):
            return
        if not self.cart.lines:
            self.notify("Your cart is empty. Press Enter on a menu item to add it.")
            return
        self.push_screen(CartScreen())

    def on_mount(self) -> None:
        self.run_worker(self._start(), exclusive=True)
        self.run_worker(prune_photo_cache, thread=True)
        self.run_worker(self._watch_orders())

    async def _start(self) -> None:
        """Blank screen, then the loading popup, then the restaurants screen."""
        logger.info("Starting TUI")
        await self.push_screen(SplashScreen())
        self.busy.begin(STARTUP_MESSAGE, delay=0)
        await asyncio.sleep(0.1)  # let the blank screen and popup paint first
        try:
            results = await asyncio.gather(
                *(fetch_provider(p) for p in self.providers.values())
            )
        finally:
            await self.busy.end(STARTUP_MESSAGE)
        await self.switch_screen(RestaurantsScreen(dict(zip(self.providers, results))))

    async def on_unmount(self) -> None:
        await asyncio.gather(
            self.swiggy._http.aclose(), self.zomato._http.aclose(), return_exceptions=True
        )


def main() -> None:
    app = FoodieTui()
    app.graphics_protocol = graphics_protocol()
    app.run()


if __name__ == "__main__":
    main()
