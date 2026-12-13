import { FALLBACK_NODES, type NodeDefinition } from "../lib/nodeCatalog";

/**
 * The catalogue the editor draws.
 *
 * The server is the source of truth (`GET /api/nodes`) so a new backend node
 * appears without a dashboard release. If the endpoint is missing — older
 * backend, or the API is down — the editor falls back to the bundled mirror and
 * keeps working. Authentication is the gateway's HttpOnly session cookie, sent
 * by `credentials: "include"`; no identity header is used.
 */

let cache: NodeDefinition[] | null = null;
let inflight: Promise<NodeDefinition[]> | null = null;

function withDefaults(nodes: NodeDefinition[]): NodeDefinition[] {
  // The server sends the same shape; normalise in case a field is omitted.
  // Read a Folder is removed from product scope, so drop it if an older
  // server still lists it.
  return nodes
    .filter((node) => String(node.type) !== "document_reader")
    .map((node) => ({
      ...node,
      defaults: node.defaults ?? {},
      fields: (node.fields ?? []).map((field) => ({ ...field })),
    }));
}

export async function loadNodeCatalog(): Promise<NodeDefinition[]> {
  if (cache) return cache;
  if (inflight) return inflight;

  inflight = (async () => {
    try {
      const response = await fetch("/api/nodes", {
        headers: { accept: "application/json" },
        credentials: "include",
      });
      if (!response.ok) throw new Error(`catalogue unavailable (${response.status})`);
      const payload = (await response.json()) as { nodes?: NodeDefinition[] };
      if (!Array.isArray(payload.nodes) || payload.nodes.length === 0) {
        throw new Error("catalogue was empty");
      }
      cache = withDefaults(payload.nodes);
      return cache;
    } catch {
      cache = FALLBACK_NODES;
      return cache;
    } finally {
      inflight = null;
    }
  })();

  return inflight;
}

/** Test hook: forget the fetched catalogue. */
export function resetNodeCatalog(): void {
  cache = null;
}
