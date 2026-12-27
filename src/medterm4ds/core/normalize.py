"""Source vocabulary normalization."""

# Lowercase source label per source — used by SearchResult.system_label and
# ExtractionResult.system_label (previously duplicated inline in both files).
# Adding a new source here updates both surfaces; missing one means search
# hits and extraction hits for that source render with the raw SAB as the
# system URL.
SOURCE_LABELS: dict[str, str] = {
    "SNOMEDCT_US": "snomedct_us",
    "RXNORM": "rxnorm",
    "ICD10CM": "icd10",
    "ICD10PCS": "icd10pcs",
    "LNC": "lnc",
    "CPT": "cpt",
    "HCPCS": "hcpcs",
    "CVX": "cvx",
}


def source_label(source: str) -> str:
    """Return the lowercase system label for a source, defaulting to lower(source)."""
    return SOURCE_LABELS.get(source, source.lower())


# Pairwise UMLS SAB aliases (both directions). A source filter or search
# constraint naming one member must also admit its partner. Single source
# of truth for services/search.py (_ancestor_fallback) and
# services/extraction.py (_first_matching_concept); engines/fhir/__init__.py
# keeps its URI-side LOINC aliasing separately (registry-side concern).
SOURCE_SAB_ALIASES: dict[str, tuple[str, ...]] = {
    "LNC": ("LOINC",),
    "LOINC": ("LNC",),
    "RXNORM": ("ATC",),
    "ATC": ("RXNORM",),
    "SNOMED": ("SNOMEDCT_US",),
    "SNOMEDCT_US": ("SNOMED",),
}


def require_source_name(name: object, position: int) -> None:
    """A source-filter entry must be a string (EV5648-4): a non-string is
    a named ``TypeError`` naming its position. The one wording, for every
    reader of a source list."""
    if not isinstance(name, str):
        raise TypeError(
            f"sources[{position}] must be a string, got "
            f"{type(name).__name__}"
        )


def expand_source_aliases(names) -> set[str]:
    """Resolve ``names`` to SABs and widen each with its pairwise SAB aliases.

    A name is first resolved through ``SOURCE_MAP`` (the library's own name
    registry: ``lookup("SNOMED CT", ...)`` and ``lookup("RXN", ...)`` accept
    them), then widened pairwise. EV5649-1 (QC-16): the search modes used
    only the pairwise step, so ``sources=["SNOMED CT"]`` / ``["RXN"]`` /
    ``["ICD-10-CM"]`` silently returned nothing where the SAB served rows.
    """
    sab_names = []
    for position, name in enumerate(names):
        require_source_name(name, position)
        sab_names.append(normalize_source(name.upper()))
    widened = set(sab_names)
    for name in tuple(widened):
        widened.update(SOURCE_SAB_ALIASES.get(name, ()))
    return widened


SOURCE_MAP = {
    "LOINC": "LNC",
    "LNC": "LNC",
    "ICD10CM": "ICD10CM",
    "ICD10-CM": "ICD10CM",
    "ICD-10-CM": "ICD10CM",  # official spelling of the code system name (EV1503-1)
    "ICD10PCS": "ICD10PCS",
    "ICD9CM": "ICD9CM",  # UMLS SAB (ICD-9-CM diagnoses and procedures)
    "ICD-9-CM": "ICD9CM",  # official spelling of the code system name (EV5634-3)
    "ICD10-PCS": "ICD10PCS",
    "ICD-10-PCS": "ICD10PCS",
    "SNOMED": "SNOMEDCT_US",
    "SNOMEDCT": "SNOMEDCT_US",
    "SNOMEDCT_US": "SNOMEDCT_US",
    "SNOMED CT": "SNOMEDCT_US",
    "RXNORM": "RXNORM",
    "RXN": "RXNORM",
    "NDC": "NDC",
    "NDC11": "NDC",
    "ATC": "ATC",
    "MSH": "MSH",
    "MESH": "MSH",
    "CPT": "CPT",
    "HCPCS": "HCPCS",
    "CVX": "CVX",
}


def normalize_source(source: str) -> str:
    """Normalize source aliases to UMLS source abbreviations.

    EV08-QA-02 (MEDIUM, run-2): non-string input previously either
    crashed deep inside with a raw ``AttributeError`` (``source=123`` →
    "'int' object has no attribute 'strip'") or — for falsy non-strings
    like ``[]`` — was returned unchanged and silently accepted
    downstream (``CodeRef(source=[])`` constructed fine). Fail loud on
    the wrong TYPE at this canonical boundary; empty/whitespace string
    passthrough is preserved (emptiness is rejected by
    ``validate_source_sab`` at the tool boundaries).
    """
    if not isinstance(source, str):
        raise TypeError(
            f"source must be a string, got {type(source).__name__}"
        )
    if not source.strip():
        return source
    return SOURCE_MAP.get(source.strip().upper(), source.strip().upper())


# The inventory every bundled surface prepares and advertises by default. It
# lives beside normalize_source because the engine layer needs it (the
# default scope of prepare_cache) and an engine must not import the service
# layer for a constant.
DEFAULT_INVENTORY_SOURCES = (
    "ICD10CM",
    "ICD10PCS",
    "HCPCS",
    "SNOMEDCT_US",
    "RXNORM",
    "LNC",
    "CVX",
    "CPT",
    # QC-341 (EC-15 LOW): ATC was added to SYSTEM_TO_FHIR_URI (QC-006)
    # without extending this default, so MCP prepare_cache scope / health()
    # 'sources' and CLI data-setup defaults silently excluded ATC while the
    # FHIR CapabilityStatement advertised it.
    "ATC",
)


def reject_lone_surrogate(field: str, value: str) -> None:
    """Reject a string holding a lone UTF-16 surrogate (U+D800..U+DFFF).

    EV5666-2 (MEDIUM): a lone surrogate is not a character. Python carries
    one from ``surrogateescape`` decoding (a file path, an argv byte, a
    Windows-1252 export) or a JSON reader, and it passes every ``str`` check.
    The first thing that encodes it fails: DuckDB's binder raised a raw
    ``RuntimeError`` and took the whole batch with it. The message is the
    one ``services.search`` established for a query (EV5648-2), so every
    field names itself the same way.
    """
    for index, character in enumerate(value):
        if 0xD800 <= ord(character) <= 0xDFFF:
            raise ValueError(
                f"{field} contains a lone UTF-16 surrogate (U+{ord(character):04X}) "
                f"at position {index}; it is not encodable text"
            )


def validate_source_sab(source: str) -> None:
    """Reject empty/whitespace and URI/OID-form source names.

    QC-422 (MEDIUM): the CLI (_code_source_pairs, QC-324/378) and MCP
    (_validate_source_sab, QC-322/389) boundaries reject these inputs, but
    the Python facade funneled the same inputs into the service layer, which
    returned success-shaped empty data. Canonical messages live here so every
    surface inherits identical diagnostics. An UNKNOWN-but-well-formed SAB is
    valid (it legitimately resolves to not-found); only malformed forms are
    rejected.
    """
    # EV08-QA-02 (MEDIUM, run-2): non-string input crashed on the
    # ``source.strip()`` below with a raw AttributeError. Fail loud on
    # the wrong TYPE (mirroring normalize_source) so every surface that
    # funnels through this canonical guard gets an identical, named
    # TypeError instead.
    if not isinstance(source, str):
        raise TypeError(
            f"source must be a string, got {type(source).__name__}"
        )
    if not source.strip():
        raise ValueError(
            "source must be a non-empty vocabulary name (UMLS SAB, "
            f"e.g. SNOMEDCT_US), got {source!r}."
        )
    reject_lone_surrogate("source", source)
    # The name is judged on its stripped form: a comma-separated inventory
    # carries its separators' spaces ('SNOMED, urn:oid:...').
    stripped = source.strip()
    if "://" in stripped or stripped.lower().startswith("urn:oid:"):
        raise ValueError(
            f"source expects a UMLS SAB string (e.g. SNOMEDCT_US), got "
            f"{source!r} (looks like a URI/OID). FHIR URIs are not accepted "
            f"here; use the SAB form."
        )


def validate_code_nonempty(code: str) -> None:
    """Reject empty/whitespace code values (QC-324 empty-code family).

    An empty code is never a valid invocation — reject with a diagnostic
    instead of a success-shaped null-field record.
    """
    if not code.strip():
        raise ValueError(f"code must be a non-empty string, got {code!r}")
    reject_lone_surrogate("code", code)


def normalize_icd10_to_category(code: str) -> str:
    """Map an ICD-10-CM code to its category-level parent.

    ICD-10-CM codes have a regular structure: letter + 2 digits + optional
    decimal detail. E.g., E11.65 → E11, E11.651 → E11, J45.909 → J45.

    The condition_associations.json table is keyed by category codes (E11, J45, etc.).
    This function strips the decimal portion so that child codes resolve to
    their category-level canonical code for association lookup.

    >>> normalize_icd10_to_category("E11.65")
    'E11'
    >>> normalize_icd10_to_category("E11")
    'E11'
    >>> normalize_icd10_to_category("A00.0")
    'A00'
    """
    if "." in code:
        return code.split(".")[0]
    return code
