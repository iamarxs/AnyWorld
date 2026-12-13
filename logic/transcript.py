"""Non-blocking, readable HTML game transcript persistence."""

import asyncio
import logging
from datetime import datetime
from html import escape
from pathlib import Path
import re

from core.schemas import ChanceEventResult, RoundResolution, StructuredChanceRule

LOGGER = logging.getLogger(__name__)


class GameTranscript:
    """Own one session's collision-safe HTML transcript."""

    def __init__(self, log_dir: Path = Path(".logged_games")) -> None:
        """Own one session's transcript under the given log directory."""
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.path: Path | None = None
        self._finalized = False
        self._secret_actions_enabled = False
        self._io_lock = asyncio.Lock()

    async def start(
        self,
        title: str,
        initial_state: str,
        opening_scenario: str = "",
        private_guidance: str = "",
        *,
        chance_rule: StructuredChanceRule | None = None,
        secret_actions_enabled: bool = False,
        private_messages: dict[str, str] | None = None,
    ) -> None:
        """Archive the host scenario and private guidance before the opening state."""
        safe_title = re.sub(r"[^\w\s-]", "", title).strip().replace(" ", "_")[:80]
        stem = f"{datetime.now():%Y-%m-%d}-{safe_title or 'session'}"
        scenario_html = (
            f'<h2>Original scenario prompt</h2>\n<p class="state">{escape(opening_scenario)}</p>\n'
            if opening_scenario
            else ""
        )
        guidance_html = (
            "<h3>Freeform guidance</h3>\n" f'<p class="state">{escape(private_guidance)}</p>\n'
            if private_guidance
            else ""
        )
        chance_html = ""
        if chance_rule is not None:
            details = [
                ("Chance", f"{chance_rule.chance_percent}%"),
                (
                    "Timing",
                    (
                        "Every round"
                        if chance_rule.cadence == "per_round"
                        else "When the trigger occurs"
                    ),
                ),
                (
                    "Scope",
                    (
                        "Shared event for the party"
                        if chance_rule.scope == "shared"
                        else "Separate event for each eligible player"
                    ),
                ),
            ]
            if chance_rule.trigger:
                details.append(("Trigger", chance_rule.trigger))
            details.extend(
                [
                    ("Eligibility", chance_rule.eligibility or "No additional restrictions"),
                    ("Effect", chance_rule.effect),
                ]
            )
            chance_html = (
                '<h3>Chance event</h3>\n<dl class="state">'
                + "".join(f"<dt>{label}</dt><dd>{escape(value)}</dd>" for label, value in details)
                + "</dl>\n"
            )
        private_message_html = ""
        if secret_actions_enabled and private_messages:
            items = "".join(
                f"<dt>{escape(name)}</dt><dd>{escape(message)}</dd>"
                for name, message in private_messages.items()
                if message.strip()
            )
            if items:
                private_message_html = (
                    '<div class="private-events"><h3>Private messages at game start</h3>'
                    f"<dl>{items}</dl></div>\n"
                )
        guidance_html = (
            "<h2>Private DM guidance</h2>\n" + guidance_html + chance_html
            if guidance_html or chance_html
            else ""
        )
        document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{escape(title)} — Anyworld</title><style>
*{{box-sizing:border-box}}
:root{{color-scheme:dark;--background:#0b1212;--panel:#141f20;--text:#e0e9e5;
--muted:#9aaca8;--border:rgb(216 224 231 / 10%);--accent:#7bc9ab;--action-accent:#ddb780}}
body{{max-width:60rem;margin:2rem auto;padding:0 1rem;background:var(--background);
color:var(--text);font:15px/1.6 "Segoe UI",system-ui,sans-serif;overflow-wrap:anywhere;
background-image:radial-gradient(ellipse at top,#162724,var(--background) 65%)}}
header,article{{margin:1.5rem 0;padding:clamp(1rem,3vw,2rem);border:1px solid var(--border);
border-radius:1rem;background:var(--panel);box-shadow:0 12px 40px rgb(0 0 0 / 15%)}}
h1{{margin:0 0 1.5rem;color:#a3e6c9;font-size:clamp(1.4rem,4vw,2rem)}}
h2{{color:var(--accent);font-size:1.05rem;margin:1.5rem 0 .75rem}}
article>h2{{margin-top:0;padding-bottom:.35rem;border-bottom:1px solid var(--action-accent);
color:var(--action-accent)}}
h3{{color:var(--muted);font-size:.85rem;letter-spacing:.04em}}
dt{{font-weight:600}}dd{{margin:0 0 .8rem;white-space:pre-wrap}}
.state{{white-space:pre-wrap;padding:1rem 1.15rem;border-left:3px solid var(--accent);
border-radius:.65rem;background:rgb(27 44 40 / 65%);color:var(--text)}}
.dice-rolls{{padding:.6rem 1rem;background:#1c2b2b;border:1px solid var(--border);
border-radius:.65rem;margin:.8rem 0}}
.private-events{{padding:.6rem 1rem;background:#192324;border:1px solid rgb(154 172 168 / 18%);
border-radius:.65rem;margin:.8rem 0;color:#b5c2be}}
.private-events dt{{font-weight:600;color:#aebbb7}}
.private-events dd{{color:#b5c2be}}
footer{{color:var(--muted);text-align:center;padding:1rem}}
@media(max-width:700px){{body{{margin:1rem auto;padding:0 .65rem}}}}
dt.player-color-0{{color:#79c0ff}}dt.player-color-1{{color:#ffa657}}
dt.player-color-2{{color:#56d364}}dt.player-color-3{{color:#ff7b72}}
dt.player-color-4{{color:#d2a8ff}}dt.player-color-5{{color:#f2cc60}}
dt.player-color-6{{color:#a5d6ff}}dt.player-color-7{{color:#ff9bce}}
.private-events dt.player-color-0{{color:#8ba9bd}}.private-events dt.player-color-1{{color:#b89575}}
.private-events dt.player-color-2{{color:#779d7b}}.private-events dt.player-color-3{{color:#ba827f}}
.private-events dt.player-color-4{{color:#a08fb6}}.private-events dt.player-color-5{{color:#b2a36f}}
.private-events dt.player-color-6{{color:#90aabc}}.private-events dt.player-color-7{{color:#b38fa5}}
</style></head><body><header><h1>Anyworld - {escape(title)}</h1>
<p>Secret actions: {'enabled' if secret_actions_enabled else 'disabled'}</p>
{scenario_html}{guidance_html}{private_message_html}<h2>Opening scenario</h2>
<p class="state">{escape(initial_state)}</p></header><main>
"""
        async with self._io_lock:
            if self.path is not None or self._finalized:
                raise RuntimeError("Transcript has already been started or finalized")
            self._secret_actions_enabled = secret_actions_enabled
            work = asyncio.create_task(asyncio.to_thread(self._create, stem, document))
            try:
                self.path = await asyncio.shield(work)
            except asyncio.CancelledError:
                self.path = await work
                raise
        LOGGER.info("Transcript started")

    def _create(self, stem: str, document: str) -> Path:
        """Reserve and initialize one archive without racing other sessions."""
        suffix = 1
        while True:
            path = self.log_dir / f"{stem}{'' if suffix == 1 else '-' + str(suffix)}.html"
            try:
                stream = path.open("x", encoding="utf-8")
            except FileExistsError:
                suffix += 1
                continue
            try:
                with stream:
                    stream.write(document)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return path

    async def discard_uncommitted(self) -> None:
        """Remove this transaction's opening archive before allowing another start."""
        async with self._io_lock:
            if self.path is not None:
                work = asyncio.create_task(asyncio.to_thread(self.path.unlink, missing_ok=True))
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    await work
                    self.path = None
                    raise
                self.path = None

    async def append_round(
        self,
        number: int,
        actions: dict[str, str],
        resolution: RoundResolution,
        dice_results: dict[str, int] | None = None,
        player_colors: dict[str, int] | None = None,
        hidden_dice_results: dict[str, int] | None = None,
        chance_events: list[ChanceEventResult] | None = None,
        secret_actions: dict[str, str] | None = None,
        secret_resolutions: dict[str, str] | None = None,
        secret_dice_results: dict[str, int] | None = None,
        secret_check_outcomes: dict[str, str] | None = None,
    ) -> None:
        """Append a resolved round's actions, dice and results."""
        if player_colors is None:
            player_colors = {name: index for index, name in enumerate(actions)}
        actions_html = "".join(
            f"<dt{self._color_attribute(name, player_colors)}>{escape(name)}</dt>"
            f"<dd>{escape(action)}</dd>"
            for name, action in actions.items()
        )
        results_html = "".join(
            f"<dt{self._color_attribute(name, player_colors)}>{escape(name)}</dt>"
            f"<dd>{escape(result)}</dd>"
            for name, result in resolution.player_resolutions.items()
        )
        dice_section = self._render_dice_section(dice_results, player_colors=player_colors)
        private_section = self._render_dice_section(
            hidden_dice_results,
            title="Private checks from DM guidance",
            player_colors=player_colors,
        )
        event_section = ""
        triggered_events = [event for event in chance_events or [] if event.occurred]
        if triggered_events:
            event_items = "".join(
                f"<dt>{escape(result.event.source_rule)}</dt>"
                f"<dd>{escape(result.event.occurrence)}: "
                f"{result.event.chance_percent}% chance; roll {result.roll}/100; "
                f"{'triggered' if result.occurred else 'not triggered'}"
                " (conditional events apply only if the trigger occurs).</dd>"
                for result in triggered_events
            )
            event_section = (
                '<div class="dice-rolls"><h3>Private percentage events</h3>'
                f"<dl>{event_items}</dl></div>"
            )
        secret_section = ""
        if self._secret_actions_enabled:
            secret_section += self._render_dice_section(
                secret_dice_results,
                title="Secret-action checks",
                player_colors=player_colors,
                descriptions={
                    name: outcome.replace("_", " ")
                    for name, outcome in (secret_check_outcomes or {}).items()
                },
            )
            for title, entries in (
                ("Secret actions", secret_actions),
                ("Author-only outcomes", secret_resolutions),
            ):
                if entries:
                    items = "".join(
                        f"<dt{self._color_attribute(name, player_colors)}>{escape(name)}</dt>"
                        f"<dd>{escape(text)}</dd>"
                        for name, text in entries.items()
                    )
                    secret_section += (
                        '<div class="private-events">' f"<h3>{title}</h3><dl>{items}</dl></div>"
                    )
        section = f"""<article><h2>Round {number}</h2>
<h3>Player actions</h3><dl>{actions_html}</dl>
{dice_section}
{private_section}
{event_section}
{secret_section}
<h3>Results</h3><dl>{results_html}</dl><h3>Resulting state</h3>
<p class="state">{escape(resolution.global_narrative)}</p></article>
"""
        await self._write(section)
        LOGGER.info("Transcript round appended round=%d", number)

    @staticmethod
    def _color_attribute(name: str, player_colors: dict[str, int]) -> str:
        """Use join-order colors even when other participants are absent or sorted."""
        index = player_colors.get(name)
        return f' class="player-color-{index % 8}"' if isinstance(index, int) else ""

    @staticmethod
    def _render_dice_section(
        dice_results: dict[str, int] | None,
        title: str = "Dice rolls",
        player_colors: dict[str, int] | None = None,
        descriptions: dict[str, str] | None = None,
    ) -> str:
        """Render labeled public or private checks, omitting empty sections."""
        if not dice_results:
            return ""

        from logic.dice import describe_roll

        roll_items = []
        for name, value in sorted(dice_results.items()):
            description = describe_roll(value) if descriptions is None else descriptions.get(name)
            label = f"{name}: {value}/100"
            if description:
                label += f" ({description})"
            color = GameTranscript._color_attribute(name, player_colors or {})
            roll_items.append(f"<dt{color}>{escape(label)}</dt><dd></dd>")
        return (
            f'<div class="dice-rolls"><h3>{escape(title)}</h3>'
            f"<dl>{''.join(roll_items)}</dl></div>"
        )

    async def finalize(self, reason: str = "The host ended the game.") -> None:
        """Close the transcript document and mark it finalized."""
        if self.path is None or self._finalized:
            return
        ending = f"</main><footer><p>{escape(reason)}</p></footer></body></html>\n"
        await self._write(ending, final=True)
        LOGGER.info("Transcript finalized")

    async def _write(self, text: str, *, final: bool = False) -> None:
        """Serialize and append text, waiting out in-flight writes on cancel."""
        async with self._io_lock:
            if self._finalized:
                if final:
                    return
                raise RuntimeError("Transcript has already been finalized")
            # Cancelling to_thread does not stop its underlying write. Keep the lock
            # until that write finishes so finalization cannot overtake it.
            work = asyncio.create_task(asyncio.to_thread(self._append, text))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                await work
                if final:
                    self._finalized = True
                raise
            if final:
                self._finalized = True

    def _append(self, text: str) -> None:
        """Append text to the transcript file synchronously."""
        if self.path is None:
            raise RuntimeError("Transcript must be started before writing rounds")
        with self.path.open("a", encoding="utf-8") as log_file:
            log_file.write(text)
