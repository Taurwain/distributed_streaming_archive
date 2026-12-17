CREATE TABLE archive_policies (
    version bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    policy jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE archive_videos (
    id text PRIMARY KEY,
    registration jsonb NOT NULL,
    operation jsonb NOT NULL,
    revision bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (id = registration->>'id'),
    CHECK (operation->>'state' IN ('COLD', 'WARMING', 'HOT', 'COOLING', 'ERROR'))
);
