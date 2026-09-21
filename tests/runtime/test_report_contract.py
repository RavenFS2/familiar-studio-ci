"""Tests for the standard final-report contract (:mod:`omnigent.runtime.report_contract`).

Reports came back long and reworded: the same fact restated three ways, a
percentage with no gate behind it, and — the expensive one — "works in
production" asserted from a passing test rather than from anything the platform
observed. Nothing checked a worker's final message at all; the only existing
check is that ``release`` produced *some* terminal output.

The contract is eight fixed Russian headers in a fixed order. This validator is
pure and structural: it judges the SHAPE of a report, which is exactly the part
a machine can judge honestly. Whether «Работает в production» tells the truth is
the instruction's job, not the validator's, and the module says so rather than
pretending to check it.
"""

from __future__ import annotations

import pytest

from omnigent.runtime.report_contract import (
    REPORT_SECTIONS,
    report_contract_framework_instructions,
    validate_final_report,
)

_GOOD = """# Цель
Починить SSH-преflight.

## Сделано
Добавлен модуль ssh_preflight и проводка в project_manage.

## Проверено
`pytest tests/runtime/test_ssh_preflight.py` — 19 passed.

## Находится в main
нет

## Работает в production
не проверено

## Блокеры
нет

## Требуемое действие
Слить ветку после ревью.

## Риски
Пробы хоста зависят от сети.
"""


def _without(section: str) -> str:
    """Drop one section and its body from the good report."""
    lines = _GOOD.splitlines()
    out: list[str] = []
    skipping = False
    for line in lines:
        stripped = line.lstrip("#").strip()
        if stripped in REPORT_SECTIONS:
            skipping = stripped == section
        if not skipping:
            out.append(line)
    return "\n".join(out)


# ── The contract itself ───────────────────────────────────────────────────────


def test_the_eight_sections_are_fixed_and_ordered() -> None:
    assert REPORT_SECTIONS == (
        "Цель",
        "Сделано",
        "Проверено",
        "Находится в main",
        "Работает в production",
        "Блокеры",
        "Требуемое действие",
        "Риски",
    )


def test_a_conforming_report_passes_cleanly() -> None:
    verdict = validate_final_report(_GOOD)

    assert verdict.ok is True
    assert verdict.missing_sections == ()
    assert verdict.out_of_order == ()
    assert verdict.reason_codes == ()


@pytest.mark.parametrize("marker", ["# {}", "## {}", "**{}**", "{}:", "### {} :", "{}"])
def test_a_header_is_recognized_however_it_is_marked_up(marker: str) -> None:
    """The contract is about the sections, not about one markdown dialect."""
    body = "\n\n".join(f"{marker.format(name)}\nтекст" for name in REPORT_SECTIONS)

    assert validate_final_report(body).ok is True


def test_headers_are_matched_case_and_space_insensitively() -> None:
    body = "\n\n".join(f"#  {name.upper()}   \nтекст" for name in REPORT_SECTIONS)

    assert validate_final_report(body).ok is True


# ── Missing and misordered ────────────────────────────────────────────────────


@pytest.mark.parametrize("section", REPORT_SECTIONS)
def test_every_missing_section_is_named(section: str) -> None:
    verdict = validate_final_report(_without(section))

    assert verdict.ok is False
    assert verdict.missing_sections == (section,)
    assert "missing_sections" in verdict.reason_codes


def test_an_empty_report_names_all_eight_rather_than_one_complaint() -> None:
    verdict = validate_final_report("")

    assert verdict.missing_sections == REPORT_SECTIONS
    assert "empty_report" in verdict.reason_codes


def test_prose_with_no_headers_at_all_is_the_failure_this_exists_for() -> None:
    verdict = validate_final_report(
        "Я всё сделал, тесты зелёные, думаю можно катить в прод. Работает на 95%."
    )

    assert verdict.ok is False
    assert verdict.missing_sections == REPORT_SECTIONS


def test_sections_out_of_order_are_named() -> None:
    swapped = (
        _GOOD.replace("## Проверено", "## ЗАМЕНА")
        .replace("## Сделано", "## Проверено")
        .replace("## ЗАМЕНА", "## Сделано")
    )

    verdict = validate_final_report(swapped)

    assert verdict.ok is False
    assert verdict.out_of_order != ()
    assert "out_of_order" in verdict.reason_codes


def test_a_duplicated_section_is_refused() -> None:
    verdict = validate_final_report(_GOOD + "\n## Риски\nещё риски\n")

    assert verdict.ok is False
    assert "duplicate_sections" in verdict.reason_codes


# ── Substance rules a validator can honestly check ────────────────────────────


def test_a_section_left_empty_is_not_a_filled_section() -> None:
    verdict = validate_final_report(_GOOD.replace("Слить ветку после ревью.", ""))

    assert verdict.ok is False
    assert "empty_sections" in verdict.reason_codes
    assert "Требуемое действие" in verdict.empty_sections


def test_a_percentage_without_a_named_gate_is_flagged() -> None:
    verdict = validate_final_report(_GOOD.replace("нет", "готово на 95%", 1))

    assert verdict.ok is False
    assert "percentage_without_gate" in verdict.reason_codes


def test_a_percentage_beside_a_named_gate_is_fine() -> None:
    report = _GOOD.replace(
        "`pytest tests/runtime/test_ssh_preflight.py` — 19 passed.",
        "`pytest -q` — 19 passed, покрытие 95%.",
    )

    assert validate_final_report(report).ok is True


def test_a_non_string_report_is_a_verdict_not_a_crash() -> None:
    for value in (None, 7, {"text": "Цель"}, b"bytes"):
        verdict = validate_final_report(value)  # type: ignore[arg-type]
        assert verdict.ok is False
        assert "empty_report" in verdict.reason_codes


def test_the_verdict_is_immutable() -> None:
    verdict = validate_final_report(_GOOD)
    with pytest.raises(AttributeError):
        verdict.ok = False  # type: ignore[misc]


# ── The instruction ───────────────────────────────────────────────────────────


def test_the_instruction_names_every_section_and_stays_compact() -> None:
    instructions = report_contract_framework_instructions()

    assert len(instructions) == 1
    text = instructions[0]
    for section in REPORT_SECTIONS:
        assert section in text, section
    assert len(text) < 1200


def test_the_instruction_states_the_two_rules_that_cost_the_most() -> None:
    text = report_contract_framework_instructions()[0]

    assert "нет" in text and "не проверено" in text
    assert "%" in text
