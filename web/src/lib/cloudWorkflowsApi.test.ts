// Unit tests for the cloud workflow frontend SDK: OpenAPI paths, patch-only
// create bodies, typed OmnigentError codes, secret-key stripping, and bounded
// preview/download. `authenticatedFetch` is mocked so we never hit a network.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as identity from "./identity";
import {
  CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES,
  CLOUD_DOWNLOAD_FILENAME_MAX_LENGTH,
  CLOUD_PROVIDER_HOPLITE,
  CLOUD_PROVIDER_JULES,
  type CloudWorkflowApiError,
  createCloudTask,
  downloadCloudArtifact,
  getCloudProviderStatus,
  getCloudTask,
  listCloudEvents,
  listCloudTasks,
  parseContentDispositionFilename,
  parseContentLength,
  previewCloudArtifact,
  providerStatusFromWire,
  readBoundedResponseBytes,
  safeProviderWebUrl,
  sanitizeDownloadFilename,
  stripSecretFields,
  taskFromWire,
} from "./cloudWorkflowsApi";

vi.mock("./identity", () => ({
  authenticatedFetch: vi.fn(),
}));

const fetchMock = vi.mocked(identity.authenticatedFetch);

function mockResponse(
  body: unknown,
  init?: { ok?: boolean; status?: number; headers?: Record<string, string>; blob?: Blob },
): Response {
  const headers = new Headers(init?.headers);
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: init?.ok === false ? "Error" : "OK",
    headers,
    json: async () => body,
    blob: async () => init?.blob ?? new Blob(["patch"]),
    text: async () => (typeof body === "string" ? body : JSON.stringify(body)),
  } as unknown as Response;
}

function streamResponse(
  chunks: Uint8Array[],
  headers: Record<string, string>,
  status = 200,
): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      controller.close();
    },
  });
  return new Response(stream, { status, headers });
}

const TASK_WIRE = {
  id: "task_1",
  object: "cloud.task",
  project_id: "proj_1",
  provider: "jules",
  source_id: "sources/github/acme/repo",
  starting_branch: "main",
  base_sha: "abc1234",
  state: "queued",
  provider_task_id: "prov_1",
  web_url: "https://jules.google.com/task/1",
  error_code: null,
  error: null,
  created_at: 100,
  updated_at: 110,
  terminal_at: null,
  prompt: "should-not-surface",
  secret_ref: "env:JULES_API_KEY",
};

beforeEach(() => {
  fetchMock.mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("stripSecretFields", () => {
  it("drops secret-named keys at any depth and leaves safe fields", () => {
    expect(
      stripSecretFields({
        configured: true,
        secret_ref: "env:JULES_API_KEY",
        nested: { api_secret: "x", ok: 1 },
      }),
    ).toEqual({ configured: true, nested: { ok: 1 } });
  });
});

describe("providerStatusFromWire", () => {
  it("never returns secret refs and defaults missing capabilities to false", () => {
    const status = providerStatusFromWire({
      provider: "jules",
      configured: true,
      status: "ready",
      workflow: "patch_only",
      secret_ref: "env:JULES_API_KEY",
      capabilities: { patch: true, cancel: false, pull_request: true, extra: true },
    });
    expect(status).toEqual({
      provider: "jules",
      configured: true,
      status: "ready",
      workflow: "patch_only",
      capabilities: {
        private_github: false,
        polling: false,
        streaming: false,
        cancel: false,
        patch: true,
        branch: false,
        pull_request: true,
        artifacts: false,
        logs: false,
      },
    });
    expect(JSON.stringify(status).toLowerCase()).not.toContain("secret");
  });
});

describe("taskFromWire", () => {
  it("keeps known fields and drops prompt/secret keys", () => {
    const task = taskFromWire(TASK_WIRE);
    expect(task.id).toBe("task_1");
    expect(task.state).toBe("queued");
    expect(task).not.toHaveProperty("prompt");
    expect(JSON.stringify(task).toLowerCase()).not.toContain("secret");
    expect(JSON.stringify(task)).not.toContain("should-not-surface");
  });
});

describe("getCloudProviderStatus", () => {
  it("GETs /v1/cloud/providers/jules and sanitizes the payload", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        provider: "jules",
        configured: false,
        status: "not_configured",
        workflow: "patch_only",
        capabilities: null,
        secret_ref: "env:JULES_API_KEY",
      }),
    );
    const status = await getCloudProviderStatus();
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/cloud/providers/jules");
    expect(status.configured).toBe(false);
    expect(JSON.stringify(status).toLowerCase()).not.toContain("secret");
  });
});

describe("listCloudTasks / getCloudTask", () => {
  it("lists owner-scoped tasks for a project", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ object: "list", data: [TASK_WIRE] }));
    const tasks = await listCloudTasks("proj_1");
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects/proj_1/cloud/tasks");
    expect(tasks).toHaveLength(1);
    expect(tasks[0].id).toBe("task_1");
  });

  it("gets a single task", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(TASK_WIRE));
    const task = await getCloudTask("proj_1", "task_1");
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects/proj_1/cloud/tasks/task_1");
    expect(task.provider_task_id).toBe("prov_1");
  });
});

describe("createCloudTask", () => {
  it("POSTs the provider and leaves output_mode for the server to derive", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(TASK_WIRE));
    await createCloudTask("proj_1", {
      source_id: "sources/github/acme/repo",
      starting_branch: "main",
      prompt: "Fix it",
      title: "Fix",
    });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      provider: CLOUD_PROVIDER_JULES,
      source_id: "sources/github/acme/repo",
      starting_branch: "main",
      prompt: "Fix it",
      title: "Fix",
    });
  });

  it("names a non-default provider when one is given", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(TASK_WIRE));
    await createCloudTask("proj_1", {
      provider: CLOUD_PROVIDER_HOPLITE,
      source_id: "sources/hoplite/prj_1/acme/repo",
      starting_branch: "main",
      prompt: "Fix it",
    });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      provider: CLOUD_PROVIDER_HOPLITE,
      source_id: "sources/hoplite/prj_1/acme/repo",
      starting_branch: "main",
      prompt: "Fix it",
    });
  });

  it("surfaces quota/auth/ambiguous codes from the OmnigentError JSON", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { code: "cloud_quota_refused", message: "Provider quota refused the task" } },
        { ok: false, status: 429 },
      ),
    );
    await expect(
      createCloudTask("proj_1", {
        source_id: "s",
        starting_branch: "main",
        prompt: "Fix it",
      }),
    ).rejects.toMatchObject({
      name: "CloudWorkflowApiError",
      code: "cloud_quota_refused",
      status: 429,
    } satisfies Partial<CloudWorkflowApiError>);
  });
});

describe("listCloudEvents", () => {
  it("returns metadata-only events and clamps the page size", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        object: "list",
        has_more: true,
        data: [
          {
            id: "evt_1",
            object: "cloud.event",
            provider_event_id: "event-1",
            occurred_at: 101,
            originator: "agent",
            description: "Patch ready",
            artifacts: [
              {
                id: "art_1",
                object: "cloud.artifact",
                kind: "patch",
                media_type: "text/x-diff",
                base_commit: null,
                checksum: "abc",
                byte_size: 12,
                created_at: 101,
                content: "should-not-be-here",
              },
            ],
          },
        ],
      }),
    );
    const listed = await listCloudEvents("proj_1", "task_1", 999);
    expect(String(fetchMock.mock.calls[0][0])).toContain("limit=100");
    expect(listed.has_more).toBe(true);
    expect(listed.data[0].artifacts[0]).not.toHaveProperty("content");
  });
});

describe("previewCloudArtifact / downloadCloudArtifact", () => {
  it("requests a bounded preview", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "art_1",
        object: "cloud.artifact",
        kind: "patch",
        media_type: "text/x-diff",
        base_commit: null,
        checksum: "abc",
        byte_size: 10,
        created_at: 101,
        content: "0123",
        truncated: true,
      }),
    );
    const preview = await previewCloudArtifact("proj_1", "task_1", "art_1", 4);
    expect(String(fetchMock.mock.calls[0][0])).toContain("/preview?limit=4");
    expect(preview.content).toBe("0123");
    expect(preview.truncated).toBe(true);
  });

  it("streams a Content-Length-bounded body and never calls response.blob()", async () => {
    const click = vi.fn();
    const remove = vi.fn();
    const created: { download?: string } = {};
    vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
      if (tag === "a") {
        const anchor = { click, remove, rel: "", href: "", download: "" };
        created.download = "";
        Object.defineProperty(anchor, "download", {
          get: () => created.download,
          set: (value: string) => {
            created.download = value;
          },
        });
        return anchor as unknown as HTMLAnchorElement;
      }
      return document.createElement(tag);
    });
    vi.spyOn(document.body, "appendChild").mockImplementation((node) => node);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:artifact");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    const blobSpy = vi.spyOn(Response.prototype, "blob");
    const body = new TextEncoder().encode("diff");
    fetchMock.mockResolvedValueOnce(
      new Response(body, {
        status: 200,
        headers: {
          "content-length": String(body.byteLength),
          "content-disposition": 'attachment; filename="cloud-artifact-art_1.patch"',
        },
      }),
    );
    await downloadCloudArtifact("proj_1", "task_1", "art_1");
    expect(fetchMock.mock.calls[0][0]).toContain("/download");
    expect(click).toHaveBeenCalled();
    expect(created.download).toBe("cloud-artifact-art_1.patch");
    expect(blobSpy).not.toHaveBeenCalled();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:artifact");
  });
});

describe("safeProviderWebUrl", () => {
  it("keeps https URLs and drops everything else", () => {
    expect(safeProviderWebUrl("https://jules.google.com/task/1")).toBe(
      "https://jules.google.com/task/1",
    );
    expect(safeProviderWebUrl("http://jules.google.com/task/1")).toBeNull();
    expect(safeProviderWebUrl("javascript:alert(1)")).toBeNull();
    expect(safeProviderWebUrl("https://user:pass@jules.google.com/task/1")).toBeNull();
    expect(safeProviderWebUrl("/relative")).toBeNull();
  });
});

describe("taskFromWire web_url", () => {
  it("strips non-https provider URLs before they reach the UI", () => {
    expect(taskFromWire({ ...TASK_WIRE, web_url: "javascript:alert(1)" }).web_url).toBeNull();
    expect(taskFromWire({ ...TASK_WIRE, web_url: "http://evil.example/x" }).web_url).toBeNull();
    expect(taskFromWire(TASK_WIRE).web_url).toBe("https://jules.google.com/task/1");
  });
});

describe("bounded artifact download", () => {
  it("rejects an oversized Content-Length without reading the body", async () => {
    const blobSpy = vi.spyOn(Response.prototype, "blob");
    const res = streamResponse([new Uint8Array(8).fill(1)], {
      "content-length": String(CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES + 1),
    });
    await expect(
      readBoundedResponseBytes(res, CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES),
    ).rejects.toMatchObject({
      name: "CloudWorkflowApiError",
      message: expect.stringMatching(/exceeds the 65536-byte download limit/),
    });
    expect(blobSpy).not.toHaveBeenCalled();
  });

  it("rejects missing Content-Length as an unsafe unknown-length stream", async () => {
    const blobSpy = vi.spyOn(Response.prototype, "blob");
    const res = streamResponse([new Uint8Array([1, 2, 3])], {});
    await expect(
      readBoundedResponseBytes(res, CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES),
    ).rejects.toMatchObject({
      name: "CloudWorkflowApiError",
      message: expect.stringMatching(/unknown-length stream/),
    });
    expect(blobSpy).not.toHaveBeenCalled();
  });

  it("rejects an invalid Content-Length", () => {
    expect(() => parseContentLength("nope")).toThrow(/Content-Length is invalid/);
    expect(parseContentLength(null)).toBeNull();
    expect(parseContentLength("12")).toBe(12);
  });

  it("enforces the streaming cap when the body exceeds the declared length", async () => {
    const bytes = new Uint8Array(32).fill(7);
    const res = streamResponse([bytes], { "content-length": "8" });
    await expect(
      readBoundedResponseBytes(res, CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES),
    ).rejects.toMatchObject({
      name: "CloudWorkflowApiError",
      message: expect.stringMatching(/exceeded the 65536-byte limit/),
    });
  });

  it("returns the streamed bytes when Content-Length is within the cap", async () => {
    const bytes = new TextEncoder().encode("ok-patch");
    const res = streamResponse([bytes], { "content-length": String(bytes.byteLength) });
    const got = await readBoundedResponseBytes(res, CLOUD_ARTIFACT_DOWNLOAD_MAX_BYTES);
    expect(Array.from(got)).toEqual(Array.from(bytes));
  });

  it("refuses downloadCloudArtifact when Content-Length is missing", async () => {
    const click = vi.fn();
    vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
      if (tag === "a") {
        return {
          click,
          remove: vi.fn(),
          rel: "",
          href: "",
          download: "",
        } as unknown as HTMLAnchorElement;
      }
      return document.createElement(tag);
    });
    fetchMock.mockResolvedValueOnce(
      new Response(new TextEncoder().encode("diff"), { status: 200 }),
    );
    await expect(downloadCloudArtifact("proj_1", "task_1", "art_1")).rejects.toMatchObject({
      message: expect.stringMatching(/unknown-length stream/),
    });
    expect(click).not.toHaveBeenCalled();
  });
});

describe("download filename sanitization", () => {
  it("parses quoted and RFC 5987 Content-Disposition names", () => {
    expect(
      parseContentDispositionFilename('attachment; filename="cloud-artifact-art_1.patch"'),
    ).toBe("cloud-artifact-art_1.patch");
    expect(parseContentDispositionFilename("attachment; filename*=UTF-8''safe.patch")).toBe(
      "safe.patch",
    );
  });

  it("strips path separators, control chars, reserved names, and over-long names", () => {
    expect(sanitizeDownloadFilename("../../etc/passwd", "fallback.patch")).toBe("passwd");
    expect(sanitizeDownloadFilename("foo\\bar.patch", "fallback.patch")).toBe("bar.patch");
    expect(sanitizeDownloadFilename("evil\nname.patch", "fallback.patch")).toBe("evilname.patch");
    expect(sanitizeDownloadFilename("CON.patch", "fallback.patch")).toBe("fallback.patch");
    expect(sanitizeDownloadFilename("aux", "fallback.patch")).toBe("fallback.patch");
    const long = `${"a".repeat(CLOUD_DOWNLOAD_FILENAME_MAX_LENGTH + 40)}.patch`;
    const sanitized = sanitizeDownloadFilename(long, "fallback.patch");
    expect(sanitized.length).toBeLessThanOrEqual(CLOUD_DOWNLOAD_FILENAME_MAX_LENGTH);
    expect(sanitized.endsWith(".patch")).toBe(true);
  });

  it("uses a sanitized fallback when the header is a reserved device name", async () => {
    const click = vi.fn();
    const created: { download?: string } = {};
    vi.spyOn(document, "createElement").mockImplementation((tag: string) => {
      if (tag === "a") {
        const anchor = { click, remove: vi.fn(), rel: "", href: "", download: "" };
        Object.defineProperty(anchor, "download", {
          get: () => created.download,
          set: (value: string) => {
            created.download = value;
          },
        });
        return anchor as unknown as HTMLAnchorElement;
      }
      return document.createElement(tag);
    });
    vi.spyOn(document.body, "appendChild").mockImplementation((node) => node);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:artifact");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    const body = new TextEncoder().encode("diff");
    fetchMock.mockResolvedValueOnce(
      new Response(body, {
        status: 200,
        headers: {
          "content-length": String(body.byteLength),
          "content-disposition": 'attachment; filename="CON.patch"',
        },
      }),
    );
    await downloadCloudArtifact("proj_1", "task_1", "art_1");
    expect(created.download).toBe("cloud-artifact-art_1.patch");
  });
});
