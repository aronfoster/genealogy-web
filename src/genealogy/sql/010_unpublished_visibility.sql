-- Accept both spellings without rewriting staged records or changing reader roles.
ALTER TABLE genealogy.entity_stage
  DROP CONSTRAINT entity_stage_visibility_check,
  ADD CONSTRAINT entity_stage_visibility_check
    CHECK (visibility IN ('public','family','unpublished','admin','withheld'));
