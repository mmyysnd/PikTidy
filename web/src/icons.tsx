import type { CSSProperties } from "react";

export type IconName =
  | "search"
  | "follow"
  | "tasks"
  | "settings"
  | "folder"
  | "download"
  | "close"
  | "plus"
  | "chevron"
  | "check"
  | "warning"
  | "refresh"
  | "film"
  | "link"
  | "arrowUp"
  | "arrowDown"
  | "subtitle"
  | "cloud"
  | "logout"
  | "more"
  | "back"
  | "pause"
  | "play";
const paths: Record<IconName, string> = {
  search: "M21 21l-5-5M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0",
  follow:
    "M12 3v3m0 12v3M3 12h3m12 0h3M6 6l2 2m8 8 2 2M18 6l-2 2M8 16l-2 2M12 8l1.2 2.8L16 12l-2.8 1.2L12 16l-1.2-2.8L8 12l2.8-1.2z",
  tasks: "M9 6h12M9 12h12M9 18h12M3 5l1 1 2-2M3 11l1 1 2-2M3 17l1 1 2-2",
  settings:
    "M10 3h4l.8 3 2 .9 2.7-.9 2 3.5-2 2.1v2.4l2 2.1-2 3.5-2.7-.9-2 .9L14 23h-4l-.8-2.5-2-.9-2.7.9-2-3.5 2-2.1v-2.4l-2-2.1 2-3.5 2.7.9 2-.9zM15.5 13a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0",
  folder: "M3 6h6l2 2h10v11H3z",
  download: "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  close: "m6 6 12 12M18 6 6 18",
  plus: "M12 5v14M5 12h14",
  chevron: "m9 5 7 7-7 7",
  check: "m5 12 4 4L19 6",
  warning: "m12 3 10 18H2zM12 9v5m0 3v.2",
  refresh: "M20 7a8 8 0 1 0 1 7M20 3v5h-5",
  film: "M3 4h18v16H3zM7 4v16m10-16v16M3 9h4m-4 6h4m10-6h4m-4 6h4",
  link: "m9 15 6-6M8 16l-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0m2 10a4 4 0 0 0 6 0l4-4a4 4 0 0 0-6-6l-1 1",
  arrowUp: "M12 20V4m-6 6 6-6 6 6",
  arrowDown: "M12 4v16m-6-6 6 6 6-6",
  subtitle: "M3 5h18v14H3zM6 10h4m4 0h4M6 14h7m3 0h2",
  cloud: "M7 18h11a4 4 0 0 0 0-8 6 6 0 0 0-11-2 5 5 0 0 0 0 10",
  logout: "M9 4H3v16h6m7-13 5 5-5 5m-9-5h14",
  more: "M5 12h.01M12 12h.01M19 12h.01",
  back: "M20 12H4m6-6-6 6 6 6",
  pause: "M7 5v14M17 5v14",
  play: "m7 4 13 8-13 8z",
};

export function Icon({
  name,
  size = 20,
  className,
  style,
}: {
  name: IconName;
  size?: number;
  className?: string;
  style?: CSSProperties;
}) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
      style={style}
    >
      <path d={paths[name]} />
    </svg>
  );
}

export function BrandMark({ size = 38 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 48 48" aria-hidden="true">
      <rect x="3" y="3" width="42" height="42" rx="13" fill="currentColor" />
      <path
        d="M14 14h13l7 7v15H14zM26 14v8h8M19 28h10M19 33h7"
        fill="none"
        stroke="#fff"
        strokeWidth="2.5"
        strokeLinejoin="round"
        strokeLinecap="round"
      />
    </svg>
  );
}
