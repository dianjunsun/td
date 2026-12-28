const TOKEN_KEY = "td-token";
const USER_KEY = "td-user";
const ADMIN_KEY = "td-admin";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export function authToken() {
  return localStorage.getItem(TOKEN_KEY) || "";
}

export function storedUser() {
  return localStorage.getItem(USER_KEY) || "";
}

export function storedAdmin() {
  return localStorage.getItem(ADMIN_KEY) === "1";
}

export function setAuth(token: string, username: string, admin = false) {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, username);
  localStorage.setItem(ADMIN_KEY, admin ? "1" : "0");
}

export function clearAuth() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
  localStorage.removeItem(ADMIN_KEY);
}

export async function apiBlob(path: string): Promise<Blob> {
  const headers = new Headers();
  const token = authToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const response = await fetch(path, { headers });
  if (!response.ok) {
    let message = "请求失败";
    try {
      const data = JSON.parse(await response.text());
      if (typeof data?.detail === "string") message = data.detail;
    } catch {
      /* 图片接口失败时不一定是 JSON */
    }
    throw new ApiError(response.status, message);
  }
  return response.blob();
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  headers.set("Content-Type", "application/json");
  const token = authToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const response = await fetch(path, { ...init, headers });
  const text = await response.text();
  const data = text ? JSON.parse(text) : null;
  if (!response.ok) {
    const detail = data?.detail;
    const message = typeof detail === "string"
      ? detail
      : Array.isArray(detail)
        ? detail.map((item) => item.msg || JSON.stringify(item)).join("；")
        : "请求失败";
    throw new ApiError(response.status, message);
  }
  return data as T;
}
