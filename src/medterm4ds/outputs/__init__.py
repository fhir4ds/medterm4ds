"""Output helpers for terminology service results."""

from .checkpoint import (
    OutputPosition,
    default_checkpoint_path,
    read_output_position,
    write_checkpointed_rows,
)
from .fhir import (
    DEFAULT_CONCEPT_MAP_URL,
    FHIR_CODE_SYSTEMS,
    FHIR_EQUIVALENCES,
    PATIENT_FRIENDLY_SYSTEM,
    code_system_uri,
    concept_map_to_fhir,
    fhir_equivalence,
    write_fhir_concept_map,
)
from .records import (
    to_csv_record,
    to_dataframe,
    to_pandas,
    to_polars,
    to_record,
    to_records,
    write_csv,
    write_jsonl,
)
from .render import (
    flatten_optimize_rule_row,
    render_output,
    render_table,
    render_tree,
)

__all__ = [
    "DEFAULT_CONCEPT_MAP_URL",
    "FHIR_CODE_SYSTEMS",
    "FHIR_EQUIVALENCES",
    "OutputPosition",
    "PATIENT_FRIENDLY_SYSTEM",
    "code_system_uri",
    "concept_map_to_fhir",
    "default_checkpoint_path",
    "read_output_position",
    "render_output",
    "render_table",
    "render_tree",
    "to_csv_record",
    "to_dataframe",
    "to_pandas",
    "to_polars",
    "to_record",
    "to_records",
    "fhir_equivalence",
    "flatten_optimize_rule_row",
    "write_checkpointed_rows",
    "write_csv",
    "write_fhir_concept_map",
    "write_jsonl",
]
