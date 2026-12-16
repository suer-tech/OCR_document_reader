-- Run as the table owner outside a transaction for CREATE INDEX CONCURRENTLY.
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_pipeline_events_quality_signal
    ON public.pipeline_events (created_at) WHERE step_name IN ('quality_signal','json_repair');
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE OR REPLACE VIEW public.ops_quality_signals WITH (security_barrier=true) AS
SELECT e.created_at AS detected, CASE WHEN e.step_name='json_repair' THEN 'json_' || e.status ELSE e.status END AS route, e.id AS row_id,
       e.payload->>'event_id' AS event_id, e.payload->>'delivery' AS delivery_id,
       e.payload->>'attempt' AS attempt, e.payload->>'count' AS pages,
       e.payload->>'worker' AS worker, e.payload->>'revision' AS revision,
       r.id AS pipeline_run_id, r.document_id, r.profile_id, r.page_type,
       r.status, r.created_at AS received, r.started_at, r.retry_count, r.finished_at,
       CASE WHEN d.document_type IN ('court_decision','rtk','rtk2','rtk3','passport_main',
            'passport_registration','bankruptcy_application','procedure_completion',
            'financial_manager_report','unknown') THEN d.document_type END AS document_type,
       d.source_type, i.id AS ingest_id,
       CASE WHEN i.external_id ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
            THEN i.external_id END AS external_id,
       e.payload->>'model' AS model, e.payload->>'service' AS service,
       e.payload->>'primary' AS primary_model, e.payload->'codes' AS codes,
       e.payload->'names' AS names, e.payload->>'before' AS populated_before,
       e.payload->>'after' AS populated_after, e.payload->>'review' AS review,
       e.payload->>'retry' AS retry
FROM public.pipeline_events e
JOIN public.pipeline_runs r ON r.id=e.pipeline_run_id
JOIN public.documents d ON d.id=r.document_id
LEFT JOIN public.ingest_requests i ON i.pipeline_run_id=r.id
WHERE e.step_name IN ('quality_signal','json_repair');
REVOKE ALL ON public.ops_quality_signals FROM PUBLIC;
GRANT SELECT ON public.ops_quality_signals TO ops_reader;
COMMIT;
