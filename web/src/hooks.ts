import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";

export function useData<T>(
  path: string,
  { active = true, interval = 0 }: { active?: boolean; interval?: number } = {},
) {
  const [value, setValue] = useState<T | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [version, setVersion] = useState(0);
  const lastPath = useRef(path);
  const reload = useCallback(() => setVersion((prior) => prior + 1), []);
  useEffect(() => {
    window.addEventListener("piktidy:data-changed", reload);
    return () => window.removeEventListener("piktidy:data-changed", reload);
  }, [reload]);
  useEffect(() => {
    if (lastPath.current !== path) {
      lastPath.current = path;
      setValue(null);
      setError(null);
    }
    if (!active) return;
    let mounted = true;
    let timeout: ReturnType<typeof setTimeout> | undefined;
    let controller = new AbortController();
    async function read() {
      if (!mounted) return;
      controller = new AbortController();
      try {
        const next = await api<T>(path, { signal: controller.signal });
        if (mounted && !controller.signal.aborted) {
          setValue(next);
          setError(null);
        }
      } catch (failure) {
        if (mounted && !controller.signal.aborted) setError(failure);
      }
      if (mounted && interval)
        timeout = setTimeout(() => {
          if (!document.hidden) void read();
          else timeout = setTimeout(() => void read(), interval);
        }, interval);
    }
    void read();
    return () => {
      mounted = false;
      controller.abort();
      clearTimeout(timeout);
    };
  }, [path, active, interval, version]);
  return { value, error, reload, setValue };
}

export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const pending = useRef(false);
  const run = useCallback(
    async <T>(action: () => Promise<T>, done?: (value: T) => void) => {
      if (pending.current) return;
      pending.current = true;
      setBusy(true);
      setError(null);
      try {
        const result = await action();
        done?.(result);
        return result;
      } catch (failure) {
        setError(failure);
      } finally {
        pending.current = false;
        setBusy(false);
      }
    },
    [],
  );
  return { busy, error, setError, run };
}
