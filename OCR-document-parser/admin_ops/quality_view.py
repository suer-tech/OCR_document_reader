"""Generate a value-free monitoring view from the deployed profile contracts."""
from pathlib import Path


def generate(profiles):
    import yaml

    cases = []
    for path in sorted(profiles.glob("*.yaml")):
        fields = yaml.safe_load(path.read_text(encoding="utf-8"))["fields"]
        required = [key for key, spec in fields.items() if spec.get("required")]
        if not required:
            continue
        if not all(name.isascii() and name.isidentifier() for name in [path.stem, *required]):
            raise ValueError("Invalid profile or field name")
        cases.append(f"WHEN '{path.stem}' THEN ARRAY{required}")
    if not cases:
        raise ValueError("No contracts found")
    branches = "\n".join(cases)
    return f"""
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE OR REPLACE VIEW public.ops_result_health WITH (security_barrier=true) AS
SELECT r.id, r.finished_at, r.profile_id,
       NOT EXISTS (SELECT FROM jsonb_each(obj - 'processing_started_at') f
                   WHERE f.value NOT IN ('null','[]','{{}}')
                   AND f.value #>> '{{}}' !~ '^[[:space:]]*$') AS empty_result,
       ARRAY(SELECT k FROM unnest(CASE r.profile_id
{branches}
ELSE ARRAY[]::text[] END) k
             WHERE (s.data::jsonb -> k -> 'presence_check' ->> 'status') IS DISTINCT FROM 'absent'
               AND (obj -> k IS NULL OR obj -> k IN ('null','[]','{{}}')
                OR obj ->> k ~ '^[[:space:]]*$')) AS missing
FROM public.pipeline_runs r
LEFT JOIN (SELECT pipeline_run_id, max(id) AS latest FROM public.structured_versions
           GROUP BY pipeline_run_id) ids ON ids.pipeline_run_id=r.id
LEFT JOIN public.structured_versions s ON s.id=ids.latest
CROSS JOIN LATERAL (
    SELECT coalesce(jsonb_object_agg(key, CASE WHEN jsonb_typeof(value)='object' AND value ? 'value'
                                              THEN value->'value' ELSE value END), '{{}}'::jsonb) AS obj
    FROM jsonb_each(CASE WHEN jsonb_typeof(s.data::jsonb)='object' THEN s.data::jsonb ELSE '{{}}'::jsonb END)
) v
WHERE r.status='done';
REVOKE ALL ON public.ops_result_health FROM PUBLIC;
GRANT SELECT ON public.ops_result_health TO ops_reader;
COMMIT;
"""


if __name__ == "__main__":
    print(generate(Path(__file__).resolve().parents[1] / "src/ocr_platform/config/pipelines/profiles"))
