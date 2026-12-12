-- Manual compaction surface: shadow older messages with one summary.
ALTER TABLE sessions ADD COLUMN compacted_through_seq INTEGER;
ALTER TABLE sessions ADD COLUMN compacted_summary TEXT;
