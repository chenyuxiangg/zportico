-- agent.graph：图模型资产目录 + 会话绑定 + 运行态（四张表）。
-- 语义见 docs/design/zportico-with-graph.html §9.1。

-- 图资产目录（文件态 graph_paths 扫描 ∪ API 注册态）。
CREATE TABLE IF NOT EXISTS graph_models (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    version     TEXT NOT NULL DEFAULT '1.0',
    dsl_json    TEXT NOT NULL,
    graph_hash  TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'api',   -- file | api
    updated_at  TEXT NOT NULL
);

-- 会话 → 图绑定（一个会话一个图；存 dsl_json 保证「用旧图」）。
CREATE TABLE IF NOT EXISTS session_graphs (
    session_id     TEXT PRIMARY KEY,
    graph_model_id TEXT NOT NULL,
    graph_hash     TEXT NOT NULL,
    dsl_json       TEXT NOT NULL,
    status         TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

-- 节点态（parent_node_id 供子图 run 树，M4）。
CREATE TABLE IF NOT EXISTS graph_node_states (
    session_id     TEXT NOT NULL,
    node_id        TEXT NOT NULL,
    parent_node_id TEXT,
    status         TEXT NOT NULL,
    attempt        INTEGER NOT NULL DEFAULT 0,
    input_json     TEXT NOT NULL DEFAULT '{}',
    output_json    TEXT,
    error          TEXT,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (session_id, node_id)
);

-- 边态。
CREATE TABLE IF NOT EXISTS graph_edge_states (
    session_id    TEXT NOT NULL,
    edge_index    INTEGER NOT NULL,
    edge_id       TEXT NOT NULL,
    data_json     TEXT,
    delivered     INTEGER NOT NULL DEFAULT 0,
    verdict_json  TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (session_id, edge_index)
);
