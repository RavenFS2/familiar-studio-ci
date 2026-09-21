"""One fixed shape for a final report, and a structural check that it was used.

What went wrong
---------------

Final reports came back long and reworded — the same fact restated three ways,
a percentage with no gate behind it, and, most expensively, "works in
production" asserted on the strength of a passing test rather than on anything
the platform had observed. A reader could not tell, without re-deriving the
work, which claims were evidence and which were paraphrase.

Nothing checked a worker's final message. The one existing check on a delivery
is that the ``release`` action produced *some* terminal output
(``omnigent/server/routes/project_governance.py``): presence, not shape, and
certainly not substance.

The contract
------------

Eight Russian headers, in this order, each a short factual block:

    Цель · Сделано · Проверено · Находится в main · Работает в production ·
    Блокеры · Требуемое действие · Риски

Two of them exist precisely because they were the claims that misled:
«Находится в main» and «Работает в production» must read ``нет`` or ``не
проверено`` unless the platform observed evidence otherwise. Neither is a thing
an agent can know from its own work — a green test says nothing about a merge,
and a merge says nothing about a deployment.

What this module does and does not check
----------------------------------------

:func:`validate_final_report` is pure and **structural**. It judges the shape —
are all eight sections present, in order, each with a body; does a percentage
travel with a named gate — because that is the part a machine can judge
honestly. It deliberately does NOT try to decide whether «Работает в production»
is *true*: that would require the evidence the report is supposed to carry, and
a checker that guesses at truth would license exactly the confident-but-wrong
claim this contract exists to stop. That rule is carried to the agent as an
instruction (:func:`report_contract_framework_instructions`) and, at the
``release`` seam, the verdict is attached to the reply rather than enforced —
a badly shaped report is worth flagging, never worth destroying the delivery it
describes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The eight sections, in the order a report must present them. Order is part of
#: the contract: a reader scanning ten reports should find the same fact in the
#: same place every time, which is most of what makes a standard format worth
#: having.
REPORT_SECTIONS: tuple[str, ...] = (
    "Цель",
    "Сделано",
    "Проверено",
    "Находится в main",
    "Работает в production",
    "Блокеры",
    "Требуемое действие",
    "Риски",
)

#: Markup a header may be dressed in. The contract is about the sections, not
#: about one markdown dialect, so a heading, a bold run, a numbered item and a
#: bare line all count as the same header.
_HEADER_DECORATION = re.compile(r"^[\s#*_>\-–—]*(?:\d+[.)]\s*)?(.*?)[\s#*_:：]*$")

#: A percentage is a claim about completeness. It means something only when a
#: named gate produced it, and a named gate in a report is a command or artifact
#: in backticks — so a ``%`` on a line with no backticked span is a number with
#: nothing behind it.
_PERCENTAGE = re.compile(r"\d\s*%")
_NAMED_GATE = re.compile(r"`[^`]+`")


@dataclass(frozen=True)
class ReportVerdict:
    """
    The structural judgement on one final report.

    :param ok: Whether the report satisfies every structural rule. Equivalent to
        ``not reason_codes`` — a verdict never reports a problem it does not also
        code.
    :param missing_sections: Required sections that do not appear, in contract
        order.
    :param out_of_order: Sections that appear before a section that must precede
        them, in the order they were found.
    :param empty_sections: Sections present as a header with no body under them.
        A header alone answers nothing.
    :param reason_codes: Short stable codes for each problem found —
        ``empty_report``, ``missing_sections``, ``out_of_order``,
        ``duplicate_sections``, ``empty_sections``, ``percentage_without_gate``.
    """

    ok: bool
    missing_sections: tuple[str, ...] = ()
    out_of_order: tuple[str, ...] = ()
    empty_sections: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()


def report_contract_framework_instructions() -> tuple[str, ...]:
    """
    The one instruction that tells an agent how its final result must be shaped.

    Deliberately a single compact string: it joins a list of framework
    instructions that is already long, and an instruction nobody reads to the end
    is not an instruction.

    :returns: A one-element tuple, for splicing into
        :func:`~omnigent.runtime.prompt.runtime_framework_instructions`.
    """
    headers = " · ".join(REPORT_SECTIONS)
    return (
        "Твой финальный результат должен состоять ровно из этих восьми заголовков "
        f"в этом порядке: {headers}. Каждый — короткий блок фактов, без пересказа "
        "того, что уже сказано выше. В «Проверено» пиши команду и её результат, "
        "а не впечатление. «Находится в main» и «Работает в production» — это не "
        "то, что ты можешь знать по своей работе: зелёный тест ничего не говорит "
        "о слиянии, а слияние ничего не говорит о выкатке, поэтому пиши там "
        "«нет» или «не проверено», пока платформа не наблюдала обратного. "
        "Проценты (%) указывай только рядом с названным гейтом в обратных "
        "кавычках, который их выдал; процент без гейта — это не измерение.",
    )


def _header_of(line: str) -> str | None:
    """
    Return the contract section this line is a header for, if any.

    :param line: One line of the report.
    :returns: The canonical section name, or ``None``.
    """
    match = _HEADER_DECORATION.match(line.strip())
    if match is None:
        return None
    candidate = " ".join(match.group(1).split()).casefold()
    if not candidate:
        return None
    for section in REPORT_SECTIONS:
        if candidate == section.casefold():
            return section
    return None


def _sections_in(text: str) -> tuple[list[str], dict[str, str]]:
    """
    Split a report into the sections it declares and their bodies.

    :param text: The report.
    :returns: ``(found_in_document_order, body_by_section)``. A repeated section
        keeps its first body; the repetition is reported separately.
    """
    found: list[str] = []
    bodies: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        header = _header_of(line)
        if header is not None:
            found.append(header)
            current = header
            bodies.setdefault(header, [])
            continue
        if current is not None:
            bodies[current].append(line)
    return found, {name: "\n".join(lines).strip() for name, lines in bodies.items()}


def _misordered(found: list[str]) -> tuple[str, ...]:
    """
    Name the sections that appear before a section that must precede them.

    Reported as "which sections broke the order", not merely "the order is
    wrong": the author has to know where to look.

    :param found: Sections in the order the document declares them.
    :returns: The offending sections, in document order.
    """
    rank = {section: index for index, section in enumerate(REPORT_SECTIONS)}
    seen: list[str] = []
    offenders: list[str] = []
    for section in found:
        if section in seen:
            continue
        if seen and rank[section] < rank[seen[-1]]:
            offenders.append(section)
        seen.append(section)
    return tuple(offenders)


def validate_final_report(text: object) -> ReportVerdict:
    """
    Judge the structure of a final report against the contract.

    Structural only, by design — see the module docstring. A non-string (a
    missing report, a structured payload, raw bytes) is a verdict, never an
    exception: this runs on a delivery path where raising would turn a badly
    shaped report into a failed release.

    :param text: The agent's final report.
    :returns: The :class:`ReportVerdict`.
    """
    if not isinstance(text, str) or not text.strip():
        return ReportVerdict(
            ok=False,
            missing_sections=REPORT_SECTIONS,
            reason_codes=("empty_report",),
        )

    found, bodies = _sections_in(text)
    missing = tuple(section for section in REPORT_SECTIONS if section not in bodies)
    duplicated = tuple(section for section in REPORT_SECTIONS if found.count(section) > 1)
    out_of_order = _misordered(found)
    empty = tuple(
        section for section in REPORT_SECTIONS if section in bodies and not bodies[section]
    )
    ungated = any(
        _PERCENTAGE.search(line) and not _NAMED_GATE.search(line) for line in text.splitlines()
    )

    codes: list[str] = []
    if not found:
        codes.append("empty_report")
    if missing:
        codes.append("missing_sections")
    if out_of_order:
        codes.append("out_of_order")
    if duplicated:
        codes.append("duplicate_sections")
    if empty:
        codes.append("empty_sections")
    if ungated:
        codes.append("percentage_without_gate")

    return ReportVerdict(
        ok=not codes,
        missing_sections=missing,
        out_of_order=out_of_order,
        empty_sections=empty,
        reason_codes=tuple(codes),
    )


__all__ = [
    "REPORT_SECTIONS",
    "ReportVerdict",
    "report_contract_framework_instructions",
    "validate_final_report",
]
