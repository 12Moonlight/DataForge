-- Expand multimodal_bundles.modality CHECK constraint in-place safely under
-- PRAGMA foreign_keys = ON inside BEGIN EXCLUSIVE (no dual v1/v2 tables).
CREATE TABLE multimodal_bundles_v140 (
    bundle_id            TEXT PRIMARY KEY,
    schema_version       TEXT NOT NULL,
    modality             TEXT NOT NULL CHECK (modality IN (
        'text',
        'vlm',
        'audio_stt',
        'embedding',
        'audio_tts',
        'image_diffusion',
        'video_qa',
        'video_diffusion'
    )),
    bundle_digest        TEXT NOT NULL,
    manifest_artifact_id TEXT NOT NULL,
    shard_count          INTEGER NOT NULL CHECK (shard_count >= 1),
    sample_count         INTEGER NOT NULL CHECK (sample_count >= 0),
    total_asset_bytes    INTEGER NOT NULL CHECK (total_asset_bytes >= 0),
    created_at           TEXT NOT NULL
);

INSERT INTO multimodal_bundles_v140 (
    bundle_id,
    schema_version,
    modality,
    bundle_digest,
    manifest_artifact_id,
    shard_count,
    sample_count,
    total_asset_bytes,
    created_at
)
SELECT
    bundle_id,
    schema_version,
    modality,
    bundle_digest,
    manifest_artifact_id,
    shard_count,
    sample_count,
    total_asset_bytes,
    created_at
FROM multimodal_bundles;

CREATE TABLE multimodal_bundle_assets_v140 (
    bundle_id    TEXT NOT NULL REFERENCES multimodal_bundles_v140(bundle_id) ON DELETE CASCADE,
    asset_digest TEXT NOT NULL REFERENCES multimodal_assets(asset_digest) ON DELETE RESTRICT,
    rel_path     TEXT NOT NULL,
    split        TEXT NOT NULL CHECK (split IN ('train', 'val', 'test')),
    split_group  TEXT NOT NULL,
    PRIMARY KEY (bundle_id, rel_path)
);

INSERT INTO multimodal_bundle_assets_v140 (
    bundle_id,
    asset_digest,
    rel_path,
    split,
    split_group
)
SELECT
    bundle_id,
    asset_digest,
    rel_path,
    split,
    split_group
FROM multimodal_bundle_assets;

DROP TABLE multimodal_bundle_assets;
DROP TABLE multimodal_bundles;

ALTER TABLE multimodal_bundles_v140 RENAME TO multimodal_bundles;
ALTER TABLE multimodal_bundle_assets_v140 RENAME TO multimodal_bundle_assets;

CREATE INDEX idx_multimodal_bundle_assets_digest
    ON multimodal_bundle_assets(asset_digest);

-- Pointer-first storage for heavy multimodal artifacts/traces (keeps IPC <= 1 MiB).
CREATE TABLE IF NOT EXISTS multimodal_artifact_pointers (
    pointer_id    TEXT PRIMARY KEY,
    asset_digest  TEXT NOT NULL REFERENCES multimodal_assets(asset_digest) ON DELETE CASCADE,
    modality      TEXT NOT NULL CHECK (modality IN (
        'text',
        'vlm',
        'audio_stt',
        'embedding',
        'audio_tts',
        'image_diffusion',
        'video_qa',
        'video_diffusion'
    )),
    uri           TEXT NOT NULL,
    byte_size     INTEGER NOT NULL CHECK (byte_size >= 0),
    frame_start   INTEGER,
    frame_end     INTEGER,
    time_start_ms INTEGER,
    time_end_ms   INTEGER,
    sample_rate   INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_multimodal_artifact_pointers_digest
    ON multimodal_artifact_pointers(asset_digest);
