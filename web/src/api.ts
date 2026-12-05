export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;
  constructor(status: number, body: unknown) {
    const value =
      body && typeof body === "object" ? (body as Record<string, unknown>) : {};
    super(
      typeof value.message === "string"
        ? value.message
        : status === 0
          ? "连接中断，请检查服务是否正在运行。"
          : `请求未完成（${status}），请重试。`,
    );
    this.name = "ApiError";
    this.status = status;
    this.code = typeof value.code === "string" ? value.code : "REQUEST_FAILED";
    this.details = value;
  }
}

let csrfToken = "";
export function setCsrfToken(value?: string) {
  csrfToken = value ?? "";
}
export function requestId() {
  return crypto.randomUUID();
}
export type RequestOptions = {
  method?: string;
  body?: unknown;
  signal?: AbortSignal;
  requestId?: string;
};

export async function api<T = Record<string, unknown>>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const headers = new Headers({ Accept: "application/json" });
  if (options.body !== undefined)
    headers.set("Content-Type", "application/json");
  if (csrfToken && options.method && options.method !== "GET")
    headers.set("X-CSRF-Token", csrfToken);
  if (options.requestId) headers.set("Idempotency-Key", options.requestId);
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      method: options.method ?? "GET",
      headers,
      credentials: "same-origin",
      body:
        options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError")
      throw error;
    throw new ApiError(0, null);
  }
  const nextCsrf = response.headers.get("X-CSRF-Token");
  if (nextCsrf) csrfToken = nextCsrf;
  if (response.status === 204) return undefined as T;
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const code =
      body && typeof body === "object"
        ? (body as Record<string, unknown>).code
        : undefined;
    if (code === "LOGIN_REQUIRED" || code === "SESSION_EXPIRED")
      window.dispatchEvent(new Event("piktidy:session-expired"));
    throw new ApiError(response.status, body);
  }
  return body as T;
}

export async function downloadFile(
  path: string,
  body: unknown,
  fallbackName: string,
) {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
      },
      body: JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, null);
  }
  if (!response.ok)
    throw new ApiError(
      response.status,
      await response.json().catch(() => null),
    );
  const header = response.headers.get("Content-Disposition") || "";
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header)?.[1];
  const plain = /filename="([^"]+)"/i.exec(header)?.[1];
  let name = plain || fallbackName;
  if (encoded) {
    try {
      name = decodeURIComponent(encoded);
    } catch {
      /* Keep the fallback name. */
    }
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
