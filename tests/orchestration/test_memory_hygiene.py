"""Tests for the agent-memory hygiene audit.

Curated memory is a small, hard-capped file that an agent edits blind
across sessions, so it rots in predictable ways: the same fact written
twice in different words, a leftover test canary, a note dated
"yesterday" that means nothing a week later, and cap pressure that
silently starts costing the agent its newest lessons. These pins fix
what counts as rot and what a clean file looks like. Problem framing
from the round-6 memory sweep (pax-beehive/paxm, VictorTaelin/OptMem,
NirDiamant/Agent_Memory_Techniques); the checks are ours, aimed at this
platform's own memory format and its own recorded rule that relative
dates must be converted to absolute ones.
"""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.orchestration.memory_hygiene import (
    ALLOW,
    ASK,
    CANARY_ARTIFACT,
    CAP_PRESSURE,
    DUPLICATE_ENTRY,
    EMPTY_ENTRY,
    NEAR_DUPLICATE_ENTRY,
    OVERSIZED_ENTRY,
    RELATIVE_DATE,
    audit_memory_text,
    main,
    split_entries,
)

_CLEAN = """Живой сервер: omnigent server в WSL на 127.0.0.1:16777.

Тесты на Windows гонять только из неповышенной оболочки.

Native-харнессы не работают на Windows-хосте, нет tmux.
"""


# ── entry splitting ──────────────────────────────────────────────────────────


def test_entries_split_on_blank_lines() -> None:
    assert len(split_entries(_CLEAN)) == 3


def test_multi_line_entry_stays_one_entry() -> None:
    text = "Первая строка\nпродолжение той же записи.\n\nВторая запись."
    entries = split_entries(text)
    assert len(entries) == 2
    assert "продолжение" in entries[0].text


def test_entries_carry_line_numbers() -> None:
    entries = split_entries(_CLEAN)
    assert [e.line for e in entries] == [1, 3, 5]


def test_empty_text_has_no_entries() -> None:
    assert split_entries("") == ()
    assert split_entries("   \n\n  ") == ()


# ── clean file ───────────────────────────────────────────────────────────────


def test_clean_memory_is_allowed() -> None:
    report = audit_memory_text(_CLEAN, cap=4000)
    assert report.outcome == ALLOW
    assert report.reason_codes == ()
    assert report.entries == 3
    assert report.used_chars == len(_CLEAN)


def test_empty_memory_is_allowed() -> None:
    # An agent that has learned nothing yet is not a hygiene problem.
    report = audit_memory_text("", cap=4000)
    assert report.outcome == ALLOW
    assert report.entries == 0


# ── duplicates ───────────────────────────────────────────────────────────────


def test_exact_duplicate_entry_is_flagged() -> None:
    text = "Сервер на порту 16777.\n\nДругая запись.\n\nСервер на порту 16777."
    report = audit_memory_text(text, cap=4000)
    assert report.outcome == ASK
    assert DUPLICATE_ENTRY in report.reason_codes


def test_duplicate_ignores_case_and_whitespace() -> None:
    text = "Сервер   на порту 16777.\n\nСЕРВЕР НА ПОРТУ 16777."
    assert DUPLICATE_ENTRY in audit_memory_text(text, cap=4000).reason_codes


def test_near_duplicate_entry_is_flagged() -> None:
    text = (
        "Тесты на Windows гонять только из неповышенной оболочки, иначе падает владение.\n\n"
        "Тесты на Windows гонять только из неповышенной оболочки, иначе падает доступ."
    )
    report = audit_memory_text(text, cap=4000)
    assert report.outcome == ASK
    assert NEAR_DUPLICATE_ENTRY in report.reason_codes


def test_different_facts_are_not_near_duplicates() -> None:
    text = (
        "Живой сервер слушает порт 16777 внутри WSL.\n\n"
        "Native-харнессы требуют tmux, поэтому на Windows не стартуют."
    )
    report = audit_memory_text(text, cap=4000)
    assert report.outcome == ALLOW


# ── canaries, relative dates, shape ──────────────────────────────────────────


def test_canary_artifact_is_flagged() -> None:
    text = "Канарейка памяти: деплой прошёл, кодовое слово СИНИЦА."
    report = audit_memory_text(text, cap=4000)
    assert report.outcome == ASK
    assert CANARY_ARTIFACT in report.reason_codes


def test_english_canary_wording_is_flagged() -> None:
    text = "Memory canary: the code word is BLUEBIRD."
    assert CANARY_ARTIFACT in audit_memory_text(text, cap=4000).reason_codes


def test_relative_date_is_flagged() -> None:
    # This platform's own memory rule: convert relative dates to absolute.
    text = "Вчера пользователь просил не трогать установленную копию."
    report = audit_memory_text(text, cap=4000)
    assert report.outcome == ASK
    assert RELATIVE_DATE in report.reason_codes


def test_absolute_date_is_fine() -> None:
    text = "2026-08-30 пользователь просил не трогать установленную копию."
    assert audit_memory_text(text, cap=4000).outcome == ALLOW


def test_oversized_entry_is_flagged() -> None:
    text = "Короткая запись.\n\n" + ("очень длинная запись " * 60)
    report = audit_memory_text(text, cap=4000)
    assert OVERSIZED_ENTRY in report.reason_codes


def test_empty_entry_between_separators_is_flagged() -> None:
    # Three blank-line runs in a row leave a stray "." entry behind.
    text = "Запись один.\n\n.\n\nЗапись два."
    assert EMPTY_ENTRY in audit_memory_text(text, cap=4000).reason_codes


# ── cap pressure ─────────────────────────────────────────────────────────────


def test_cap_pressure_flags_a_nearly_full_file() -> None:
    text = "x" * 3700
    report = audit_memory_text(text, cap=4000)
    assert report.outcome == ASK
    assert CAP_PRESSURE in report.reason_codes
    assert report.used_pct >= 90


def test_headroom_is_not_flagged() -> None:
    report = audit_memory_text("x" * 100, cap=4000)
    assert CAP_PRESSURE not in report.reason_codes
    # 100/4000 is 2.5%, and round() breaks the tie downward.
    assert report.used_pct == 2


def test_zero_cap_does_not_divide_by_zero() -> None:
    report = audit_memory_text("x" * 10, cap=0)
    assert report.used_pct == 100
    assert CAP_PRESSURE in report.reason_codes


# ── findings, determinism, CLI ───────────────────────────────────────────────


def test_findings_carry_line_and_bounded_excerpt() -> None:
    text = "Обычная запись.\n\nКанарейка памяти: кодовое слово СИНИЦА."
    report = audit_memory_text(text, cap=4000)
    finding = next(f for f in report.findings if f.code == CANARY_ARTIFACT)
    assert finding.line == 3
    assert "СИНИЦА" in finding.excerpt
    assert len(finding.excerpt) <= 160


def test_reason_codes_are_ordered_and_deduplicated() -> None:
    text = (
        "Канарейка: кодовое слово ОДИН.\n\n"
        "Канарейка: кодовое слово ДВА.\n\n"
        "Вчера что-то случилось."
    )
    report = audit_memory_text(text, cap=4000)
    assert report.reason_codes == (CANARY_ARTIFACT, RELATIVE_DATE)
    assert len([f for f in report.findings if f.code == CANARY_ARTIFACT]) == 2


def test_audit_is_deterministic() -> None:
    assert audit_memory_text(_CLEAN, cap=4000) == audit_memory_text(_CLEAN, cap=4000)


def test_report_is_json_serializable() -> None:
    payload = audit_memory_text(_CLEAN, cap=4000).to_dict()
    assert json.loads(json.dumps(payload))["outcome"] == ALLOW


def test_cli_exit_codes(tmp_path: Path, capsys) -> None:
    clean = tmp_path / "MEMORY.md"
    clean.write_text(_CLEAN, encoding="utf-8")
    assert main([str(clean)]) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == ALLOW

    dirty = tmp_path / "dirty.md"
    dirty.write_text("Канарейка: кодовое слово СИНИЦА.", encoding="utf-8")
    # 3 = findings to consolidate, same partial-result convention as the
    # skill audit; there is no DENY tier here.
    assert main([str(dirty)]) == 3
    assert json.loads(capsys.readouterr().out)["outcome"] == ASK

    assert main([str(tmp_path / "missing.md")]) == 2
    capsys.readouterr()
    assert main([]) == 2
    capsys.readouterr()


def test_cli_accepts_a_cap_override(tmp_path: Path, capsys) -> None:
    path = tmp_path / "MEMORY.md"
    path.write_text("x" * 100, encoding="utf-8")
    assert main([str(path), "--cap", "100"]) == 3
    assert CAP_PRESSURE in json.loads(capsys.readouterr().out)["reason_codes"]
    assert main([str(path), "--cap", "not-a-number"]) == 2
    capsys.readouterr()
