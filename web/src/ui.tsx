import { useEffect, useRef } from "react";
import type { ButtonHTMLAttributes, ReactNode } from "react";
import { Icon } from "./icons";
import type { IconName } from "./icons";

const openDialogs: symbol[] = [];

export function Button({
  children,
  kind = "normal",
  icon,
  busy,
  className = "",
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  kind?: "normal" | "primary" | "quiet" | "danger";
  icon?: IconName;
  busy?: boolean;
}) {
  return (
    <button
      type="button"
      {...props}
      disabled={props.disabled || busy}
      className={`button button-${kind} ${className}`}
      aria-busy={busy || props["aria-busy"] || undefined}
    >
      {busy ? (
        <span className="spinner" aria-hidden="true" />
      ) : (
        icon && <Icon name={icon} size={17} />
      )}
      {children}
    </button>
  );
}

export function Message({
  children,
  tone = "info",
}: {
  children: ReactNode;
  tone?: "info" | "success" | "warning" | "error";
}) {
  return (
    <div
      className={`message message-${tone}`}
      role={tone === "error" ? "alert" : "status"}
    >
      <Icon
        name={
          tone === "error" || tone === "warning"
            ? "warning"
            : tone === "success"
              ? "check"
              : "cloud"
        }
        size={18}
      />
      <div>{children}</div>
    </div>
  );
}

export function ErrorMessage({ error }: { error: unknown }) {
  return error ? (
    <Message tone="error">
      {error instanceof Error ? error.message : "操作未完成，请重试。"}
    </Message>
  ) : null;
}

export function Empty({
  icon = "folder",
  title,
  children,
  action,
}: {
  icon?: IconName;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="empty">
      <div className="empty-icon">
        <Icon name={icon} size={38} />
      </div>
      <h3>{title}</h3>
      {children && <p>{children}</p>}
      {action}
    </div>
  );
}

export function Dialog({
  title,
  children,
  footer,
  close,
  wide = false,
}: {
  title: string;
  children: ReactNode;
  footer?: ReactNode;
  close: () => void;
  wide?: boolean;
}) {
  const panel = useRef<HTMLElement>(null);
  const previous = useRef<HTMLElement | null>(null);
  const closeRef = useRef(close);
  closeRef.current = close;
  useEffect(() => {
    const token = Symbol("dialog");
    openDialogs.push(token);
    previous.current = document.activeElement as HTMLElement | null;
    const bodyOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    panel.current?.focus();
    function keyboard(event: KeyboardEvent) {
      if (openDialogs.at(-1) !== token) return;
      if (event.key === "Escape") {
        event.preventDefault();
        closeRef.current();
      }
      if (event.key !== "Tab") return;
      const controls = panel.current?.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex="0"]',
      );
      if (!controls?.length) {
        event.preventDefault();
        return;
      }
      const first = controls[0];
      const last = controls[controls.length - 1];
      if (
        event.shiftKey &&
        (document.activeElement === first ||
          document.activeElement === panel.current)
      ) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    document.addEventListener("keydown", keyboard);
    return () => {
      const index = openDialogs.indexOf(token);
      if (index >= 0) openDialogs.splice(index, 1);
      document.body.style.overflow = bodyOverflow;
      document.removeEventListener("keydown", keyboard);
      previous.current?.focus();
    };
  }, []);
  return (
    <div
      className="dialog-scrim"
      onClick={(event) => {
        if (event.target === event.currentTarget) close();
      }}
    >
      <section
        ref={panel}
        tabIndex={-1}
        className={`dialog ${wide ? "dialog-wide" : ""}`}
        role="dialog"
        aria-modal="true"
        aria-label={title}
      >
        <header className="dialog-header">
          <h2>{title}</h2>
          <Button kind="quiet" icon="close" aria-label="关闭" onClick={close} />
        </header>
        <div className="dialog-content">{children}</div>
        {footer && <footer className="dialog-footer">{footer}</footer>}
      </section>
    </div>
  );
}

export function formatBytes(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return "体积未知";
  if (value === 0) return "0 B";
  const index = Math.min(4, Math.floor(Math.log(value) / Math.log(1024)));
  return `${(value / 1024 ** index).toLocaleString("zh-CN", { maximumFractionDigits: index ? 1 : 0 })} ${["B", "KiB", "MiB", "GiB", "TiB"][index]}`;
}
export function formatTime(
  value?: string | number | null,
  zone = "Asia/Shanghai",
) {
  if (!value) return "尚未检查";
  const date = new Date(
    typeof value === "number" ? (value < 1e12 ? value * 1000 : value) : value,
  );
  if (Number.isNaN(date.valueOf())) return String(value);
  try {
    return new Intl.DateTimeFormat("zh-CN", {
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      timeZone: zone,
    }).format(date);
  } catch {
    return date.toLocaleString("zh-CN");
  }
}
export function filename(path: string) {
  return path.split("/").at(-1) || path;
}
