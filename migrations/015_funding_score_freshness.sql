ALTER TABLE funding_candidates ADD COLUMN score_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE funding_candidate_venue_evaluations
    ADD COLUMN score_version INTEGER NOT NULL DEFAULT 1;

UPDATE route_opportunities SET attempt_status='OBSOLETE',
    last_error='Funding score version changed; refresh required';
