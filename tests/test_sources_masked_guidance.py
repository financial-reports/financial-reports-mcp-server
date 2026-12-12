"""Skills and workflow docs must reflect web#2899 statement provenance (#234).

Since financial-reports/web#2899, GET /companies/{id}/financials/ returns
statement-level `source_filing` (`id`, `filing_type`, `release_datetime`,
`document_url`, `viewer_url`) to every account regardless of `unmask_sources`.
`sources_masked: true` only omits the candidate `sources[]` array and
`vintages[]` (when `include=vintages`), not `source_filing` or `first_reported`.

Stale pre-web#2899 skill instructions told models that `sources_masked: true`
makes `source_filing` null and withholds provenance, causing agents to claim
large companies' figures had no traceable filing.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

STALE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "source_filing claimed null when sources_masked",
        re.compile(
            r"(?:and\s+`?source_filing`?\s+is\s+(?:then\s+)?null"
            r"|`?source_filing`?\s+is\s+null\s+(?:for\s+every\s+statement\s+)?when\s+`?sources_masked`?)",
            re.I,
        ),
    ),
    (
        "no filing to cite when sources_masked is true",
        re.compile(r"when\s+`?sources_masked`?\s+is\s+true\s+there\s+is\s+no\s+filing\s+to\s+cite", re.I),
    ),
    (
        "provenance withheld when sources_masked is true",
        re.compile(r"`?sources_masked:?\s*true`?\s+the\s+provenance\s+is\s+withheld", re.I),
    ),
    (
        "stale 'provenance may not be exposed / be masked' heading",
        re.compile(r"provenance\s+may\s+(?:not\s+be\s+exposed|be\s+masked)", re.I),
    ),
    (
        "stale 'masked provenance' description",
        re.compile(r"\bmasked\s+provenance\b", re.I),
    ),
    (
        "stale 'whenever provenance is exposed' caveat",
        re.compile(r"source\s+filing\s+named\s+whenever\s+provenance\s+is\s+exposed", re.I),
    ),
]

SOURCE_FILING_KEYS = (
    "id",
    "filing_type",
    "release_datetime",
    "document_url",
    "viewer_url",
)

FINANCIALS_SKILLS = (
    "plugins/financialfilings/skills/financial-filings-research/SKILL.md",
    "plugins/financialfilings/skills/company-brief/SKILL.md",
    "plugins/financialfilings/skills/peer-comparison/SKILL.md",
)


def _flat(text: str) -> str:
    text = text.replace("\\\\n", " ").replace("\\n", " ")
    text = re.sub(r'"\s*\n\s*"', "", text)
    return re.sub(r"\s+", " ", text)


def _guidance_files(mcp_module) -> list[Path]:
    paths: list[Path] = []
    paths.extend(sorted((REPO / "plugins" / "financialfilings" / "skills").rglob("*.md")))
    paths.extend(sorted((REPO / "skills").rglob("*.md")))
    for rel in (
        "docs/WORKFLOWS.md",
        "scripts/tool_overrides.yaml",
        "scripts/generate_mcp_tools.py",
    ):
        p = REPO / rel
        if p.exists():
            paths.append(p)
    paths.append(Path(mcp_module.__file__))
    return paths


def test_no_stale_sources_masked_guidance_survives(mcp_module) -> None:
    files = _guidance_files(mcp_module)
    assert len(files) >= 12, f"unexpectedly small scan set: {files}"
    hits: list[str] = []
    for path in files:
        flat = _flat(path.read_text(encoding="utf-8"))
        for label, pattern in STALE_PATTERNS:
            if pattern.search(flat):
                rel = path.relative_to(REPO) if path.is_relative_to(REPO) else path
                hits.append(f"{rel}: {label}")
    assert not hits, "stale pre-web#2899 sources_masked guidance found:\n" + "\n".join(hits)


@pytest.mark.parametrize(
    "sample",
    [
        "`companies_financials_retrieve` returns `sources_masked: true` on many accounts,\n"
        "and `source_filing` is then null.",
        "**Exception:** when `sources_masked` is true there\nis no filing to cite.",
        "When the response carries `sources_masked: true` the provenance is withheld,",
        "### Provenance may not be exposed",
        "- **Provenance may be masked.** Where the source of a figure is not exposed",
        "data-quality checks that the tool schemas do not express: masked provenance, as-reported",
        "and the source filing named whenever provenance is exposed.",
    ],
)
def test_stale_pattern_matcher_positive_controls(sample: str) -> None:
    """Every pre-fix phrasing from #234 must be caught by STALE_PATTERNS."""
    flat = _flat(sample)
    assert any(pattern.search(flat) for _, pattern in STALE_PATTERNS), (
        f"STALE_PATTERNS failed to catch known stale sample: {sample!r}"
    )


@pytest.mark.parametrize("rel", FINANCIALS_SKILLS)
def test_financials_skills_cite_source_filing_when_sources_masked(rel: str) -> None:
    flat = _flat((REPO / rel).read_text(encoding="utf-8"))
    assert "source_filing" in flat, rel
    assert "sources_masked: true" in flat, rel
    assert re.search(r"even\s+when\s+`?sources_masked:\s*true`?", flat, re.I), rel
    assert "sources[]" in flat and "vintages[]" in flat, rel
    assert re.search(r"if\s+`?source_filing`?\s+itself\s+is\s+actually\s+`?null`?", flat, re.I), rel
    for key in SOURCE_FILING_KEYS:
        assert key in flat, f"{rel} missing source_filing key {key!r}"


def test_tool_cheatsheet_documents_source_filing_shape() -> None:
    path = REPO / "plugins/financialfilings/skills/financial-filings-research/references/tool-cheatsheet.md"
    text = path.read_text(encoding="utf-8")
    section_match = re.search(
        r"### `companies_financials_retrieve`.*?(?=\n### |\Z)",
        text,
        re.S,
    )
    assert section_match is not None
    section = _flat(section_match.group(0))
    assert "source_filing" in section
    assert "sources_masked: true" in section
    assert "sources[]" in section and "vintages[]" in section
    for key in SOURCE_FILING_KEYS:
        assert key in section, f"tool-cheatsheet missing source_filing key {key!r}"


def test_workflows_doc_cites_source_filing_when_sources_masked() -> None:
    flat = _flat((REPO / "docs/WORKFLOWS.md").read_text(encoding="utf-8"))
    assert re.search(r"source_filing.*even\s+when\s+`?sources_masked:\s*true`?", flat, re.I)
    assert "sources[]" in flat and "vintages[]" in flat


def test_source_filing_keys_match_openapi_snapshot() -> None:
    """Keep the 5 source_filing keys pinned in the skills aligned with the schema."""
    snap = json.loads((REPO / "scripts/openapi.snapshot.json").read_text(encoding="utf-8"))
    op = snap["paths"]["/companies/{id}/financials/"]["get"]
    schema = op["responses"]["200"]["content"]["application/json"]["schema"]
    stmt = schema["properties"]["periods"]["items"]["properties"]["statements"]["items"]
    props = set(stmt["properties"]["source_filing"]["properties"].keys())
    assert set(SOURCE_FILING_KEYS) == props, f"expected {set(SOURCE_FILING_KEYS)}, got {props}"
