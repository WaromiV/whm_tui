#!/usr/bin/env python3

import argparse
import math
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import tty
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from pyfiglet import Figlet
from rich.align import Align
from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text


DEFAULT_MEDIUM_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_cycle_medium_breathing.mp3"
)
DEFAULT_MEDIUM_GUIDE_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_cycle_medium_wim.mp3"
)
DEFAULT_RETENTION_PING_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_retention_ping.mp3"
)
DEFAULT_RETENTION_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_retention_music.mp3"
)
DEFAULT_RETENTION_GUIDE_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_retention_wim.mp3"
)
DEFAULT_RECOVERY_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_recovery_music.mp3"
)
DEFAULT_RECOVERY_GUIDE_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_recovery_wim.mp3"
)
DEFAULT_OUTRO_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_outro_gong.mp3"
)
DEFAULT_OUTRO_GUIDE_AUDIO = (
    Path(__file__).resolve().parent
    / "whm_assets/exported/audio/res/raw/breathing_outro_wim.mp3"
)
BREATHING_PHASES = {"inhale", "exhale"}
FIGLET_MAIN_FONT = "standard"
FIGLET_SMALL_FONT = "small"
FIGLET_SIDE_FONT = "small"


@dataclass
class SessionConfig:
    rounds: int = 3
    breaths: int = 30
    inhale_seconds: float = 1.75
    exhale_seconds: float = 1.75
    recovery_seconds: int = 15
    audio_path: Path | None = DEFAULT_MEDIUM_AUDIO
    guide_audio_path: Path | None = DEFAULT_MEDIUM_GUIDE_AUDIO
    retention_audio_path: Path | None = DEFAULT_RETENTION_AUDIO
    retention_guide_audio_path: Path | None = DEFAULT_RETENTION_GUIDE_AUDIO
    recovery_audio_path: Path | None = DEFAULT_RECOVERY_AUDIO
    recovery_guide_audio_path: Path | None = DEFAULT_RECOVERY_GUIDE_AUDIO
    outro_audio_path: Path | None = DEFAULT_OUTRO_AUDIO
    outro_guide_audio_path: Path | None = DEFAULT_OUTRO_GUIDE_AUDIO
    retention_ping_path: Path | None = DEFAULT_RETENTION_PING_AUDIO


@dataclass
class WimHofState:
    config: SessionConfig
    round_index: int = 1
    breath_index: int = 1
    phase: str = "inhale"
    phase_elapsed: float = 0.0
    session_elapsed: float = 0.0
    running: bool = True
    quit_requested: bool = False
    bell_rang: bool = False
    retention_times: list[float] = field(default_factory=list)


class AudioPlayer:
    def __init__(
        self,
        audio_path: Path | None,
        guide_audio_path: Path | None = None,
        retention_audio_path: Path | None = None,
        retention_guide_audio_path: Path | None = None,
        recovery_audio_path: Path | None = None,
        recovery_guide_audio_path: Path | None = None,
        outro_audio_path: Path | None = None,
        outro_guide_audio_path: Path | None = None,
    ):
        self.audio_path = audio_path if audio_path and audio_path.exists() else None
        self.guide_audio_path = (
            guide_audio_path if guide_audio_path and guide_audio_path.exists() else None
        )
        self.retention_audio_path = (
            retention_audio_path
            if retention_audio_path and retention_audio_path.exists()
            else None
        )
        self.retention_guide_audio_path = (
            retention_guide_audio_path
            if retention_guide_audio_path and retention_guide_audio_path.exists()
            else None
        )
        self.recovery_audio_path = (
            recovery_audio_path
            if recovery_audio_path and recovery_audio_path.exists()
            else None
        )
        self.recovery_guide_audio_path = (
            recovery_guide_audio_path
            if recovery_guide_audio_path and recovery_guide_audio_path.exists()
            else None
        )
        self.outro_audio_path = (
            outro_audio_path if outro_audio_path and outro_audio_path.exists() else None
        )
        self.outro_guide_audio_path = (
            outro_guide_audio_path
            if outro_guide_audio_path and outro_guide_audio_path.exists()
            else None
        )
        self.process = None
        self.paused = False
        self.mixed_audio_paths = {}
        self.one_shot_processes = []
        self.active_mode = None

    def phase_mode(self, phase):
        if phase in BREATHING_PHASES:
            return "breathing"
        if phase == "hold":
            return "retention"
        if phase == "recovery":
            return "recovery"
        return None

    def sources_for_mode(self, mode):
        if mode == "breathing":
            return self.audio_path, self.guide_audio_path
        if mode == "retention":
            return self.retention_audio_path, self.retention_guide_audio_path
        if mode == "recovery":
            return self.recovery_audio_path, self.recovery_guide_audio_path
        if mode == "outro":
            return self.outro_audio_path, self.outro_guide_audio_path
        return None, None

    def available(self, mode=None):
        if mode is None:
            return any(
                [
                    self.audio_path,
                    self.guide_audio_path,
                    self.retention_audio_path,
                    self.retention_guide_audio_path,
                    self.recovery_audio_path,
                    self.recovery_guide_audio_path,
                    self.outro_audio_path,
                    self.outro_guide_audio_path,
                ]
            )
        base, guide = self.sources_for_mode(mode)
        return base is not None or guide is not None

    def is_running(self):
        return self.process is not None and self.process.poll() is None

    def refresh(self):
        if self.process is not None and self.process.poll() is not None:
            self.process = None
            self.paused = False
            self.active_mode = None
        alive = []
        for proc in self.one_shot_processes:
            if proc.poll() is None:
                alive.append(proc)
            else:
                proc.wait()
        self.one_shot_processes = alive

    def play_once(self, audio_path: Path | None):
        if audio_path is None or not audio_path.exists():
            return
        proc = subprocess.Popen(
            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(audio_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.one_shot_processes.append(proc)

    def play_once_mode(self, mode):
        if not self.available(mode):
            return
        source = self.prepare_mix(mode)
        if source is None:
            return
        self.play_once(source)

    def prepare_mix(self, mode):
        base_path, guide_path = self.sources_for_mode(mode)
        if not (base_path and guide_path):
            return base_path or guide_path
        cached_path = self.mixed_audio_paths.get(mode)
        if cached_path is not None and cached_path.exists():
            return cached_path

        fd, temp_path = tempfile.mkstemp(prefix="whm_mix_", suffix=".wav")
        os.close(fd)
        mixed_path = Path(temp_path)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(base_path),
                "-i",
                str(guide_path),
                "-filter_complex",
                "amix=inputs=2:duration=longest:dropout_transition=0:weights='0.9 1.15'",
                "-c:a",
                "pcm_s16le",
                str(mixed_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.mixed_audio_paths[mode] = mixed_path
        return mixed_path

    def start(self, mode):
        if not self.available(mode):
            return
        self.stop()
        source = self.prepare_mix(mode)
        if source is None:
            return
        command = [
            "ffplay",
            "-nodisp",
            "-autoexit",
            "-loglevel",
            "quiet",
            str(source),
        ]

        self.process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.paused = False
        self.active_mode = mode

    def pause(self):
        if self.is_running() and not self.paused:
            assert self.process is not None
            os.kill(self.process.pid, signal.SIGSTOP)
            self.paused = True

    def resume(self):
        if self.is_running() and self.paused:
            assert self.process is not None
            os.kill(self.process.pid, signal.SIGCONT)
            self.paused = False

    def stop(self):
        if self.process is None:
            self.active_mode = None
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=1)
        self.process = None
        self.paused = False
        self.active_mode = None

    def cleanup(self):
        self.stop()
        for proc in self.one_shot_processes:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)
            else:
                proc.wait()
        self.one_shot_processes = []
        for mixed_path in self.mixed_audio_paths.values():
            if mixed_path.exists():
                mixed_path.unlink()
        self.mixed_audio_paths = {}


class KeyReader:
    def __init__(self):
        self.enabled = sys.stdin.isatty()
        self.fd = sys.stdin.fileno() if self.enabled else None
        self.old_settings = None

    def __enter__(self):
        if self.enabled:
            assert self.fd is not None
            self.old_settings = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.enabled and self.old_settings is not None:
            assert self.fd is not None
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_settings)

    def read_key(self):
        if not self.enabled:
            return None
        ready, _, _ = select.select([sys.stdin], [], [], 0)
        if ready:
            return sys.stdin.read(1)
        return None


def parse_args():
    parser = argparse.ArgumentParser(description="Wim Hof Method Rich TUI")
    parser.add_argument("--rounds", type=int, default=3, help="number of rounds")
    parser.add_argument("--breaths", type=int, default=30, help="breaths per round")
    parser.add_argument(
        "--inhale",
        type=float,
        default=1.75,
        help="seconds spent inhaling per breath",
    )
    parser.add_argument(
        "--exhale",
        type=float,
        default=1.75,
        help="seconds spent exhaling per breath",
    )
    parser.add_argument(
        "--recovery",
        type=int,
        default=15,
        help="seconds for the recovery breath hold",
    )
    parser.add_argument(
        "--audio-file",
        type=Path,
        default=DEFAULT_MEDIUM_AUDIO,
        help="base breathing audio track to play during inhale/exhale phases",
    )
    parser.add_argument(
        "--guide-audio-file",
        type=Path,
        default=DEFAULT_MEDIUM_GUIDE_AUDIO,
        help="spoken guide track to mix over the base breathing audio",
    )
    parser.add_argument(
        "--retention-audio-file",
        type=Path,
        default=DEFAULT_RETENTION_AUDIO,
        help="retention music bed to play during the hold phase",
    )
    parser.add_argument(
        "--retention-guide-audio-file",
        type=Path,
        default=DEFAULT_RETENTION_GUIDE_AUDIO,
        help="retention Wim guidance track to mix over the hold music",
    )
    parser.add_argument(
        "--recovery-audio-file",
        type=Path,
        default=DEFAULT_RECOVERY_AUDIO,
        help="recovery music bed to play during the recovery phase",
    )
    parser.add_argument(
        "--recovery-guide-audio-file",
        type=Path,
        default=DEFAULT_RECOVERY_GUIDE_AUDIO,
        help="recovery Wim guidance track to mix over the recovery music",
    )
    parser.add_argument(
        "--outro-audio-file",
        type=Path,
        default=DEFAULT_OUTRO_AUDIO,
        help="final outro bed to play after the last round completes",
    )
    parser.add_argument(
        "--outro-guide-audio-file",
        type=Path,
        default=DEFAULT_OUTRO_GUIDE_AUDIO,
        help="final outro Wim guidance to mix with the outro bed",
    )
    parser.add_argument(
        "--retention-ping-file",
        type=Path,
        default=DEFAULT_RETENTION_PING_AUDIO,
        help="one-shot ping to play when retention starts",
    )
    parser.add_argument(
        "--no-audio",
        action="store_true",
        help="disable the synced breathing audio track",
    )
    args = parser.parse_args()
    audio_path = None if args.no_audio else args.audio_file
    guide_audio_path = None if args.no_audio else args.guide_audio_file
    retention_audio_path = None if args.no_audio else args.retention_audio_file
    retention_guide_audio_path = (
        None if args.no_audio else args.retention_guide_audio_file
    )
    recovery_audio_path = None if args.no_audio else args.recovery_audio_file
    recovery_guide_audio_path = (
        None if args.no_audio else args.recovery_guide_audio_file
    )
    outro_audio_path = None if args.no_audio else args.outro_audio_file
    outro_guide_audio_path = None if args.no_audio else args.outro_guide_audio_file
    retention_ping_path = None if args.no_audio else args.retention_ping_file
    return SessionConfig(
        rounds=max(1, args.rounds),
        breaths=max(1, args.breaths),
        inhale_seconds=max(0.3, args.inhale),
        exhale_seconds=max(0.3, args.exhale),
        recovery_seconds=max(5, args.recovery),
        audio_path=audio_path,
        guide_audio_path=guide_audio_path,
        retention_audio_path=retention_audio_path,
        retention_guide_audio_path=retention_guide_audio_path,
        recovery_audio_path=recovery_audio_path,
        recovery_guide_audio_path=recovery_guide_audio_path,
        outro_audio_path=outro_audio_path,
        outro_guide_audio_path=outro_guide_audio_path,
        retention_ping_path=retention_ping_path,
    )


def reset_state(state):
    state.round_index = 1
    state.breath_index = 1
    state.phase = "inhale"
    state.phase_elapsed = 0.0
    state.session_elapsed = 0.0
    state.running = True
    state.bell_rang = False
    state.retention_times.clear()


def phase_total(state):
    if state.phase == "inhale":
        return state.config.inhale_seconds
    if state.phase == "exhale":
        return state.config.exhale_seconds
    if state.phase == "recovery":
        return float(state.config.recovery_seconds)
    return None


def format_clock(total_seconds):
    whole = max(0, int(total_seconds))
    minutes = whole // 60
    seconds = whole % 60
    return f"{minutes:02d}:{seconds:02d}"


def format_hold(seconds):
    return format_clock(int(seconds))


@lru_cache(maxsize=None)
def figlet_renderer(font_name):
    return Figlet(font=font_name, width=200, justify="left")


def render_figlet_value(value, style, font_name, translate_table=None):
    rendered = figlet_renderer(font_name).renderText(value)
    lines = [line.rstrip() for line in rendered.splitlines()]
    if translate_table is not None:
        lines = [line.translate(translate_table) for line in lines]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return Group(*(Text(line, style=style) for line in lines))


def displayed_breath_count(state):
    if state.phase == "complete":
        return state.config.breaths
    return min(state.breath_index, state.config.breaths)


def build_breath_counter(state, compact=False):
    _, title_style, _, _ = phase_meta(state)
    count = str(displayed_breath_count(state))
    total = f"/{state.config.breaths}"
    round_label = f"#{state.round_index}"
    main_font = FIGLET_SMALL_FONT if compact else FIGLET_MAIN_FONT

    grid = Table.grid(padding=(0, 1 if compact else 2))
    grid.add_column(justify="center")
    grid.add_column(justify="left")
    grid.add_row(
        render_figlet_value(
            count,
            title_style,
            main_font,
            None,
        ),
        Group(
            Text(total, style="bold white", justify="left"),
            Text(round_label, style="bold bright_green"),
        ),
    )
    return Align.center(grid)


def build_round_bars(state, compact=False):
    width = 18 if compact else 24
    current_round = state.round_index - 1
    table = Table.grid(padding=(0, 1))
    table.add_column(justify="right", no_wrap=True)
    table.add_column(justify="left")

    for idx in range(state.config.rounds):
        if idx < current_round:
            progress = 1.0
            fill_style = "bold bright_green"
        elif idx > current_round:
            progress = 0.0
            fill_style = "grey35"
        else:
            progress = 1.0 if state.phase == "complete" else round_progress(state)
            _, title_style, _, _ = phase_meta(state)
            fill_style = title_style

        filled = int(round(width * progress))
        empty = width - filled

        bar = Text()
        if filled:
            bar.append("=" * filled, style=fill_style)
        if empty:
            bar.append("-" * empty, style="grey27")
        table.add_row(Text(f"#{idx + 1}", style="bold bright_white"), bar)

    return Align.center(table)


def audio_status_text(state, player):
    if not player.available():
        return "audio off"
    if state.phase == "recovery" and state.running and player.is_running():
        if player.recovery_audio_path and player.recovery_guide_audio_path:
            return "recovery bed + wim live"
        if player.recovery_guide_audio_path:
            return "recovery guide live"
        return "recovery bed live"
    if state.phase == "hold" and state.running and player.is_running():
        if player.retention_audio_path and player.retention_guide_audio_path:
            return "retention bed + wim live"
        if player.retention_guide_audio_path:
            return "retention guide live"
        return "retention bed live"
    if state.phase in BREATHING_PHASES and state.running and player.is_running():
        if player.audio_path and player.guide_audio_path:
            return "medium bed + wim guide live"
        if player.guide_audio_path:
            return "wim guide live"
        return "medium bed live"
    if state.phase in BREATHING_PHASES and not state.running:
        return "audio paused"
    return "audio armed"


def phase_fraction(state):
    total = phase_total(state)
    if total is None or total <= 0:
        return 1.0
    return max(0.0, min(1.0, state.phase_elapsed / total))


def breathing_fill(state, pulse):
    fraction = phase_fraction(state)
    if state.phase == "inhale":
        fill = fraction
    elif state.phase == "exhale":
        fill = 1.0 - fraction
    elif state.phase == "hold":
        fill = 0.95 + 0.03 * math.sin(pulse * 2.5)
    elif state.phase == "recovery":
        fill = 1.0
    else:
        fill = 0.92 + 0.05 * math.sin(pulse * 3)
    return max(0.35, min(1.0, fill))


def phase_meta(state):
    if state.phase == "inhale":
        return (
            "BREATHE IN",
            "bold bright_cyan",
            "bright_cyan",
            "Deep inhale. Belly, chest, then relax the shoulders.",
        )
    if state.phase == "exhale":
        return (
            "LET GO",
            "bold bright_magenta",
            "bright_magenta",
            "Easy exhale. No force, no strain.",
        )
    if state.phase == "hold":
        return (
            "RETENTION HOLD",
            "bold bright_yellow",
            "bright_yellow",
            "After the exhale, hold until ready. Press space to take recovery breath.",
        )
    if state.phase == "recovery":
        return (
            "RECOVERY BREATH",
            "bold bright_green",
            "bright_green",
            "Big inhale in and hold for a short recovery window.",
        )
    return (
        "SESSION COMPLETE",
        "bold bright_green",
        "bright_green",
        "Nice. Reset with r or quit with q.",
    )


def status_line(state):
    if state.phase == "hold":
        return f"Hold {format_hold(state.phase_elapsed)}"
    if state.phase == "recovery":
        remaining = math.ceil(
            max(0.0, state.config.recovery_seconds - state.phase_elapsed)
        )
        return f"Recovery {remaining}s"
    if state.phase == "complete":
        return f"Session {format_clock(state.session_elapsed)}"
    remaining = max(0.0, (phase_total(state) or 0.0) - state.phase_elapsed)
    return f"Switch in {remaining:0.1f}s"


def round_progress(state):
    breath_fraction = (state.breath_index - 1) / state.config.breaths
    if state.phase == "inhale":
        breath_fraction += 0.5 * phase_fraction(state) / state.config.breaths
        return 0.8 * breath_fraction
    if state.phase == "exhale":
        breath_fraction += (0.5 + 0.5 * phase_fraction(state)) / state.config.breaths
        return 0.8 * breath_fraction
    if state.phase == "hold":
        return 0.8
    if state.phase == "recovery":
        return 0.8 + 0.2 * phase_fraction(state)
    return 1.0


def overall_progress(state):
    if state.phase == "complete":
        return 1.0
    completed_rounds = state.round_index - 1
    return min(1.0, (completed_rounds + round_progress(state)) / state.config.rounds)


def build_orb(state, pulse, compact=False, tiny=False):
    title, title_style, _, _ = phase_meta(state)
    fill = breathing_fill(state, pulse)
    width = 13 if tiny else 19 if compact else 25
    height = 5 if tiny else 7 if compact else 9
    rx = (width / 2 - 1) * fill
    ry = (height / 2 - 1) * fill
    if state.phase == "hold":
        body_char = ":"
    elif state.phase == "recovery":
        body_char = "+"
    elif state.phase == "complete":
        body_char = "*"
    else:
        body_char = "."

    rows = []
    for y in range(-(height // 2), height // 2 + 1):
        line = Text(justify="center")
        for x in range(-(width // 2), width // 2 + 1):
            if rx <= 0 or ry <= 0:
                line.append(" ")
                continue
            distance = (x / rx) ** 2 + (y / ry) ** 2
            if 0.78 <= distance <= 1.28:
                line.append("@", style=title_style)
            elif distance < 0.78:
                shimmer = 0.4 + 0.6 * ((math.sin(pulse * 4 + x * 0.6 + y) + 1) / 2)
                line.append(body_char if shimmer > 0.5 else " ", style=title_style)
            else:
                line.append(" ")
        rows.append(Align.center(line))
    rows.insert(len(rows) // 2, Align.center(Text(title, style=title_style)))
    return Group(*rows)


def build_metrics_table(state, player, compact=False):
    last_hold = (
        format_hold(state.retention_times[-1]) if state.retention_times else "--:--"
    )
    best_hold = (
        format_hold(max(state.retention_times)) if state.retention_times else "--:--"
    )

    table = Table.grid(expand=True)
    table.add_column(justify="left")
    table.add_column(justify="right")
    table.add_row("Round", f"{state.round_index}/{state.config.rounds}")
    table.add_row(
        "Breath",
        f"{min(state.breath_index, state.config.breaths)}/{state.config.breaths}",
    )
    table.add_row(
        "Cadence",
        f"{state.config.inhale_seconds:.1f}s in / {state.config.exhale_seconds:.1f}s out",
    )
    table.add_row("Last hold", last_hold)
    if not compact:
        table.add_row("Best hold", best_hold)
        table.add_row("Session", format_clock(state.session_elapsed))
        table.add_row("Audio", audio_status_text(state, player))
    return table


def build_summary_text(state, player, compact=False):
    mode = "PAUSED" if not state.running and state.phase != "complete" else "FLOWING"
    if state.phase == "complete":
        mode = "DONE"
    text = Text()
    text.append(f"{mode}", style="bold bright_white")
    text.append("  ")
    text.append(status_line(state), style="bright_white")
    text.append("  ")
    text.append(audio_status_text(state, player), style="bright_cyan")
    if compact and state.retention_times:
        text.append("  ")
        text.append(
            f"best {format_hold(max(state.retention_times))}", style="bright_green"
        )
    return text


def build_controls(compact=False):
    if compact:
        return Text(
            "p pause  space skip to hold/continue  r restart  q quit", style="grey74"
        )
    return Text(
        "p pause/resume  space skip to hold or start recovery  r restart  q quit",
        style="grey74",
    )


def render_tiny(state, player, pulse):
    _, _, border_style, instruction = phase_meta(state)
    body = Group(
        Align.center(Text("WIM HOF METHOD", style="bold white")),
        Align.center(
            Text(
                f"round {state.round_index}/{state.config.rounds}", style="bright_cyan"
            )
        ),
        build_orb(state, pulse, compact=True, tiny=True),
        Align.center(Text(status_line(state), style="bold white")),
        Align.center(
            Text(
                f"breath {min(state.breath_index, state.config.breaths)}/{state.config.breaths}",
                style="bright_white",
            )
        ),
        Align.center(Text(audio_status_text(state, player), style="bright_cyan")),
        Align.center(
            ProgressBar(total=100, completed=round_progress(state) * 100, width=24)
        ),
        Align.center(
            ProgressBar(total=100, completed=overall_progress(state) * 100, width=24)
        ),
        Align.center(Text(instruction, style="grey74")),
        Align.center(build_controls(compact=True)),
    )
    return Panel(body, border_style=border_style, padding=(0, 1), title="Breathwork")


def render_compact(state, player, pulse):
    _, _, border_style, instruction = phase_meta(state)
    body = Group(
        Align.center(Text("WIM HOF METHOD", style="bold white")),
        build_orb(state, pulse, compact=True),
        build_breath_counter(state, compact=True),
        Align.center(Text(status_line(state), style="bold white")),
        build_round_bars(state, compact=True),
        build_metrics_table(state, player, compact=True),
        Align.center(Text(instruction, style="grey74")),
        Align.center(build_controls(compact=True)),
    )
    return Panel(
        body, border_style=border_style, padding=(0, 1), title="Guided Session"
    )


def render_roomy(state, player, pulse):
    title, title_style, border_style, instruction = phase_meta(state)

    hero = Panel(
        Group(
            Align.center(Text("WIM HOF METHOD", style="bold white")),
            Align.center(Text(title, style=title_style)),
            build_orb(state, pulse),
            Text(),
            build_breath_counter(state),
            Text(),
            Align.center(Text(status_line(state), style="bold white")),
            Text(),
            build_round_bars(state),
            Text(),
            Align.center(Text(instruction, style="grey74")),
        ),
        border_style=border_style,
        padding=(1, 2),
    )

    side = Panel(
        Group(
            build_metrics_table(state, player),
            Text(),
            Align.center(build_summary_text(state, player)),
            Text(),
            Align.center(Text("session progress", style="grey74")),
            Align.center(
                ProgressBar(
                    total=100, completed=overall_progress(state) * 100, width=24
                )
            ),
        ),
        title="Stats",
        border_style="bright_blue",
        padding=(1, 2),
    )

    footer = Panel(
        Align.center(build_controls()), border_style="grey50", padding=(0, 1)
    )

    layout = Layout()
    layout.split_column(
        Layout(name="main", ratio=1),
        Layout(footer, size=3),
    )
    layout["main"].split_row(
        Layout(hero, ratio=3),
        Layout(side, ratio=2),
    )
    return layout


def render(state, player, pulse):
    size = shutil.get_terminal_size(fallback=(100, 30))
    if size.lines < 20:
        return render_tiny(state, player, pulse)
    if size.lines < 28 or size.columns < 84:
        return render_compact(state, player, pulse)
    return render_roomy(state, player, pulse)


def move_to_recovery(state):
    hold_time = state.phase_elapsed
    if len(state.retention_times) < state.round_index:
        state.retention_times.append(hold_time)
    else:
        state.retention_times[state.round_index - 1] = hold_time
    state.phase = "recovery"
    state.phase_elapsed = 0.0
    state.bell_rang = False


def finish_recovery(state):
    if state.round_index >= state.config.rounds:
        state.phase = "complete"
        state.phase_elapsed = 0.0
        state.running = False
        return
    state.round_index += 1
    state.breath_index = 1
    state.phase = "inhale"
    state.phase_elapsed = 0.0


def update_state(state, delta):
    if not state.running or state.phase == "complete":
        return

    state.session_elapsed += delta
    state.phase_elapsed += delta

    while True:
        if state.phase == "inhale":
            if state.phase_elapsed < state.config.inhale_seconds:
                return
            state.phase_elapsed -= state.config.inhale_seconds
            state.phase = "exhale"
            continue

        if state.phase == "exhale":
            if state.phase_elapsed < state.config.exhale_seconds:
                return
            state.phase_elapsed -= state.config.exhale_seconds
            if state.breath_index >= state.config.breaths:
                state.phase = "hold"
            else:
                state.breath_index += 1
                state.phase = "inhale"
            continue

        if state.phase == "recovery":
            if state.phase_elapsed < state.config.recovery_seconds:
                return
            state.phase_elapsed -= state.config.recovery_seconds
            finish_recovery(state)
            if state.phase == "complete":
                return
            continue

        return


def sync_audio(player, state, previous_phase, previous_round, previous_running):
    player.refresh()
    entered_hold = previous_phase != "hold" and state.phase == "hold"
    entered_recovery = previous_phase != "recovery" and state.phase == "recovery"
    entered_complete = previous_phase != "complete" and state.phase == "complete"
    if entered_hold:
        player.play_once(state.config.retention_ping_path)
    if entered_recovery:
        player.play_once(state.config.retention_ping_path)
    if entered_complete:
        player.play_once_mode("outro")

    target_mode = player.phase_mode(state.phase)

    if target_mode is None:
        player.stop()
        return

    if not player.available(target_mode):
        if player.active_mode != target_mode:
            player.stop()
        return

    entered_target_mode = target_mode != player.phase_mode(previous_phase)
    restarted_round = target_mode == "breathing" and previous_round != state.round_index

    if state.phase == "complete" or state.quit_requested:
        player.stop()
        return

    if entered_target_mode or restarted_round or player.active_mode != target_mode:
        player.start(target_mode)
        if not state.running:
            player.pause()
        return

    if state.running and not player.is_running():
        player.start(target_mode)
        return

    if not state.running and previous_running:
        player.pause()
    elif state.running and not previous_running:
        if player.is_running():
            player.resume()
        else:
            player.start(target_mode)


def handle_key(key, state):
    if not key:
        return
    if key in {"q", "Q"}:
        state.quit_requested = True
    elif key in {"p", "P"} and state.phase != "complete":
        state.running = not state.running
    elif key in {"r", "R"}:
        reset_state(state)
    elif key in {" ", "\r", "\n"}:
        if state.phase in BREATHING_PHASES:
            state.breath_index = state.config.breaths
            state.phase = "hold"
            state.phase_elapsed = 0.0
            state.bell_rang = False
        elif state.phase == "hold":
            move_to_recovery(state)
        elif state.phase == "complete":
            reset_state(state)


def main():
    config = parse_args()
    state = WimHofState(config=config)
    player = AudioPlayer(
        config.audio_path,
        config.guide_audio_path,
        config.retention_audio_path,
        config.retention_guide_audio_path,
        config.recovery_audio_path,
        config.recovery_guide_audio_path,
        config.outro_audio_path,
        config.outro_guide_audio_path,
    )
    console = Console()
    last_tick = time.monotonic()
    start = last_tick

    with (
        KeyReader() as reader,
        Live(
            render(state, player, 0.0),
            console=console,
            screen=True,
            refresh_per_second=20,
        ) as live,
    ):
        while not state.quit_requested:
            now = time.monotonic()
            delta = now - last_tick
            last_tick = now

            previous_phase = state.phase
            previous_round = state.round_index
            previous_running = state.running

            handle_key(reader.read_key(), state)
            update_state(state, delta)
            sync_audio(player, state, previous_phase, previous_round, previous_running)

            if state.phase in {"hold", "complete"} and not state.bell_rang:
                console.bell()
                state.bell_rang = True
            if state.phase not in {"hold", "complete"}:
                state.bell_rang = False

            live.update(render(state, player, now - start))
            time.sleep(0.05)

    player.cleanup()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
