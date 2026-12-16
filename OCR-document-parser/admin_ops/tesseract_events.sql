-- Run as the table owner outside a transaction for CREATE INDEX CONCURRENTLY.
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_pipeline_events_tesseract
    ON public.pipeline_events (created_at) WHERE step_name = 'tesseract';
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE OR REPLACE VIEW public.ops_tesseract_events WITH (security_barrier=true) AS
SELECT e.created_at AS detected, e.status AS route, e.id AS row_id,
       e.payload->>'event_id' AS event_id, e.payload->>'delivery' AS delivery_id,
       e.payload->>'attempt' AS attempt, e.payload->>'count' AS pages,
       e.payload->>'worker' AS worker, e.payload->>'revision' AS revision,
       r.id AS pipeline_run_id, r.document_id, r.profile_id, r.page_type,
       r.status, r.created_at AS received, r.started_at, r.retry_count, r.finished_at,
       d.document_type, d.source_type, i.id AS ingest_id,
       CASE WHEN i.external_id ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
            THEN i.external_id END AS external_id
FROM public.pipeline_events e
JOIN public.pipeline_runs r ON r.id=e.pipeline_run_id
JOIN public.documents d ON d.id=r.document_id
LEFT JOIN public.ingest_requests i ON i.pipeline_run_id=r.id
WHERE e.step_name='tesseract';
REVOKE ALL ON public.ops_tesseract_events FROM PUBLIC;
GRANT SELECT ON public.ops_tesseract_events TO ops_reader;
COMMIT;
