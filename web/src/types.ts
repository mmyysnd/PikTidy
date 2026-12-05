export type Category = "movie" | "tv" | "av";
export const categoryNames: Record<Category, string> = {
  movie: "电影",
  tv: "剧集",
  av: "演员与番号",
};
export type Work = {
  category: Category;
  title: string;
  year?: number | null;
  season?: number | null;
  episode?: number | null;
  part?: number | null;
  actor?: string | null;
  code?: string | null;
  suffix?: string | null;
  tags?: string[];
  actor_layer?: boolean;
  keep_subtitles?: boolean;
  metadata_id?: string | null;
  source_episode_id?: string | null;
};
export type Target = {
  work_dir: string;
  file_dir: string;
  file_path?: string | null;
  stem?: string | null;
};
export type SearchItem = {
  id: string;
  infohash?: string | null;
  title: string;
  provider_id: string;
  sources?: string[];
  size_bytes?: number | null;
  seeders?: number | null;
  downloads?: number | null;
  labels?: string[];
  magnet_state: "ready" | "needs_resolution" | "unavailable";
  needs_review?: boolean;
  dup_hint?: string;
};
export type Source = {
  candidate_id?: string;
  magnet?: string;
  update_id?: string;
  work?: Work;
  category?: Category;
  title: string;
};
export type Provider = {
  id: string;
  name?: string;
  status: string;
  message?: string;
  retry_after?: number;
};
export type SearchResult = {
  items: SearchItem[];
  providers: Provider[];
  next_cursor?: string | null;
};
export type ParsedMagnet = {
  valid: boolean;
  work?: Work;
  magnet?: string;
  error?: string | { code: string; message: string };
  duplicate?: boolean;
  line?: number;
  number?: number;
};
export type Prepare = {
  work: Work;
  target: Target;
  duplicates: {
    kind: string;
    message?: string;
    path?: string;
    task_id?: string;
  }[];
  duplicate_requires_confirm?: boolean;
  warnings?: string[];
  can_download: boolean;
  existing_task_id?: string | null;
  source?: unknown;
  target_options?: { path: string; kind?: string; recommended?: boolean }[];
  flat_candidates?: { path: string; kind?: string; target?: string }[];
  can_collect?: boolean;
  tag_options?: string[];
  target_mode?: "directory" | "flat" | "collect";
};
export type DownloadPayload = {
  candidate_id?: string;
  magnet?: string;
  update_id?: string;
  work?: Work;
  target_mode?: "directory" | "flat" | "collect";
  target_dir?: string;
  allow_duplicate?: boolean;
  force_download?: boolean;
  subtitle_auto_search?: boolean;
  quick?: boolean;
};
export type Session = {
  authenticated: boolean;
  local_mode: boolean;
  csrf_token?: string;
  password_configured?: boolean;
};
export type ProxyMode = "off" | "direct" | "node" | "subscription";
export type ProxyNode = {
  id: string;
  name: string;
  type: string;
  latency_ms?: number | null;
};
export type ProxyState = {
  mode: ProxyMode;
  configured: boolean;
  saved_mode?: ProxyMode | null;
  saved_source_label?: string | null;
  source_label?: string;
  status: "disabled" | "ready" | "starting" | "error";
  nodes: ProxyNode[];
  selected_node_id?: string | null;
  last_refresh_at?: number | string | null;
  message?: string;
  warnings?: string[];
  test?: {
    ok: boolean;
    latency_ms?: number | null;
    message?: string;
  } | null;
};
export type Settings = {
  openlist_url: string;
  token_configured: boolean;
  proxy_configured: boolean;
  tmdb_configured: boolean;
  metatube_url: string;
  metatube_token_configured: boolean;
  roots: Record<Category | "temp", string>;
  naming: Record<Category, string[]>;
  thresholds_mib: Record<Category, number>;
  stalled_minutes: number;
  keep_subtitles: boolean;
  subtitle_language: string;
  subtitle_auto_search: boolean;
  actor_layer: boolean;
  actor_aliases: Record<string, string>;
  providers: string[];
  timezone: string;
  auto_collect_flat: boolean;
  quick_order_enabled: boolean;
  quick_order_subtitle_auto_search: boolean;
  version_tag_preferences: Record<Category, string[]>;
  [key: string]: unknown;
};
export const defaultSettings: Settings = {
  openlist_url: "",
  token_configured: false,
  proxy_configured: false,
  tmdb_configured: false,
  metatube_url: "",
  metatube_token_configured: false,
  roots: { temp: "", movie: "", tv: "", av: "" },
  naming: { movie: ["title", "year"], tv: ["title", "year"], av: ["code"] },
  thresholds_mib: { movie: 100, tv: 30, av: 30 },
  stalled_minutes: 120,
  keep_subtitles: true,
  subtitle_language: "zh-CN",
  subtitle_auto_search: false,
  actor_layer: false,
  actor_aliases: {},
  providers: ["sukebei"],
  timezone: "Asia/Shanghai",
  auto_collect_flat: false,
  quick_order_enabled: false,
  quick_order_subtitle_auto_search: false,
  version_tag_preferences: { movie: [], tv: [], av: [] },
};
export type Status = {
  connected?: boolean;
  needs_attention?: number;
  active?: number;
  ready?: boolean;
  worker_enabled?: boolean;
  message?: string;
  [key: string]: unknown;
};
export type Account = { username?: string; base_path?: string };
export type Inspection = {
  account?: Account;
  version?: string;
  mount?: { mount_path?: string; driver?: string };
  warning?: string;
};
export type Browse = {
  path: string;
  parent?: string | null;
  items: { name: string; path: string; is_dir?: boolean }[];
  account?: Account;
};
export type Move = {
  source: string;
  target: string;
  kind: string;
  video_source?: string;
  season?: number;
  episode?: number;
  part?: number;
  fingerprint?: unknown;
};
export type VideoCandidate = {
  path: string;
  size?: number;
  selected?: boolean;
  season?: number | null;
  episode?: number | null;
  part?: number | null;
  reason?: string;
};
export type SegmentGroup = {
  id: string;
  video_paths: string[];
  needs_order?: boolean;
  season?: number | null;
  episode?: number | null;
};
export type ArchivePlan = {
  revision?: string;
  candidates?: VideoCandidate[];
  moves?: Move[];
  retained?: { path: string; reason?: string }[];
  subtitle_candidates?: {
    path: string;
    video_paths: string[];
    reason?: string;
  }[];
  segment_groups?: SegmentGroup[];
  warnings?: string[];
  replaceable?: boolean;
  conflicts?: { target: string; existing?: unknown; sources?: string[] }[];
  flat_candidates?: { path: string; kind?: string }[];
  flat_can_collect?: boolean;
  code?: string;
};
export type Task = {
  id: string;
  title: string;
  category: Category;
  state: string;
  work?: Work;
  infohash?: string;
  active?: boolean;
  progress?: number | null;
  task_dir?: string;
  remote_id?: string;
  remote_state?: string;
  created_at?: string | number;
  updated_at?: string | number;
  message?: string;
  code?: string;
  error?: { code?: string; message?: string } | null;
  plan?: ArchivePlan;
  files?: Move[];
  operations?: {
    action?: string;
    state?: string;
    status?: string;
    source?: string;
    target?: string;
    attempts?: number;
  }[];
  events?: { at?: string | number; message?: string; code?: string }[];
  retained?: { path: string; reason?: string }[];
  deleted?: string[];
  hidden?: boolean;
  can_retry?: boolean;
  can_hide?: boolean;
  can_rebind?: boolean;
  pending_action?: string | null;
  archived_segment_groups?: {
    id: string;
    paths: string[];
    season?: number;
    episode?: number;
    subtitles?: unknown;
  }[];
  cleanup_status?: string;
  reused?: boolean;
  subtitle_auto_search?: boolean;
  subtitle_status?: string | null;
};
export const taskNames: Record<string, string> = {
  queued: "等待下载",
  submitting: "正在提交",
  submission_unknown: "正在确认下载",
  downloading: "下载中",
  scanning: "检查文件",
  needs_review: "需要处理",
  archiving: "整理中",
  completed: "已完成",
  failed: "下载未完成",
  recovery_required: "需要继续处理",
  skipped: "已保留原文件",
};
export const taskSubtitleNames: Record<string, string> = {
  idle: "未添字幕",
  queued: "等待找字幕",
  searching: "正在找字幕",
  ready: "待选字幕",
  partial: "部分有字幕",
  not_found: "未找到字幕",
  needs_review: "字幕待处理",
  existing: "已有字幕",
  saved: "已保存字幕",
  staging: "正在保存字幕",
  uploading: "正在保存字幕",
  staged: "字幕待保存",
  publishing: "正在保存字幕",
  upload_unknown: "字幕待核对",
  publish_unknown: "字幕待核对",
  uploaded_unverified: "字幕待核对",
  failed: "字幕未完成",
};
export function jobSubtitleState(
  job: Pick<
    SubtitleJob,
    "state" | "candidates" | "events" | "search_query" | "message"
  >,
): string {
  if (job.state !== "ready") return job.state;
  if (job.candidates?.length) return "ready";
  if (
    !job.events?.length &&
    !job.search_query &&
    job.message === "选择本机的 SRT、ASS 或 VTT 字幕"
  )
    return "idle";
  return "not_found";
}
export function taskSubtitleStatus(task: Task): string | null {
  if (task.subtitle_status !== undefined) return task.subtitle_status;
  if (task.state !== "completed") return null;
  if (task.subtitle_auto_search) return "queued";
  if (task.files?.some((file) => file.kind === "subtitle")) return "existing";
  if (task.files?.some((file) => file.kind === "video")) return "idle";
  return null;
}
export const isReview = (state: string) =>
  [
    "needs_review",
    "failed",
    "recovery_required",
    "submission_unknown",
  ].includes(state);
export const taskNeedsReview = (task: Pick<Task, "state" | "cleanup_status">) =>
  isReview(task.state) || task.cleanup_status === "failed";
export const isTerminal = (state: string) =>
  ["completed", "skipped", "failed"].includes(state);
export type SubscriptionCheck = {
  status: "ok" | "failed";
  provider: string;
  source_id: string;
  at: number;
  seen?: number;
  matched?: number;
  filtered?: number;
  added?: number;
  message?: string;
  code?: string;
};
export type SubscriptionCheckResult = {
  subscription_id: string;
  title: string;
  provider: string;
  status: "ok" | "failed" | "paused" | "checking";
  seen?: number;
  matched?: number;
  filtered?: number;
  added?: number;
  message?: string;
  code?: string;
  checked_at?: number;
};
export type CheckSummary = {
  checked: number;
  failed: number;
  skipped: number;
  added: number;
  items: SubscriptionCheckResult[];
};
export type UpdateSource = {
  subscription_id: string;
  title: string;
  provider: string;
  source_id: string;
  removed?: boolean;
  detached?: boolean;
};
export type Subscription = {
  id: string;
  revision?: number;
  kind: "actor" | "series";
  provider: "r18dev" | "metatube" | "tvmaze" | "bangumi";
  source_id: string;
  source_ids?: string[];
  search_aliases?: string[];
  metatube_providers?: string[];
  title?: string | null;
  source_title?: string | null;
  paused?: boolean;
  checking?: boolean;
  start_date?: string;
  start_season?: number;
  start_episode?: number;
  include_specials?: boolean;
  exclude?: string[];
  interval_minutes?: number;
  last_attempt_at?: string | number | null;
  last_success_at?: string | number | null;
  last_check?: SubscriptionCheck | null;
  next_refresh_at?: string | number | null;
  more_pending?: boolean;
};
export type Health = {
  provider: string;
  status: string;
  message?: string;
  catalog_message?: string;
  snapshot_date?: string;
  last_success_at?: string | number;
  catalog_syncing?: boolean;
  retry_at?: string | number;
};
export type Update = {
  id: string;
  state: string;
  title: string;
  release_date?: string;
  work: Work;
  subscription_ids: string[];
  source_subscriptions?: UpdateSource[];
  candidates: SearchItem[];
  searching?: boolean;
  search_query?: string;
  search_queries?: string[];
  search_code?: string | null;
  search_message?: string;
  search_providers?: Provider[];
  last_search_at?: string | number | null;
  next_search_at?: string | number | null;
  task_id?: string;
  task_state?: string;
  orders?: {
    task_id: string;
    task_state: string;
    candidate_id?: string;
    infohash?: string;
    provider_id?: string;
  }[];
};
export const providerNames: Record<string, string> = {
  sukebei: "Sukebei",
  nyaa: "Nyaa",
  bt4g: "BT4G",
  btsow: "BTSOW",
  r18dev: "R18.dev",
  metatube: "MetaTube",
  tvmaze: "TVmaze",
  bangumi: "Bangumi",
};
export const metaTubeProviders: {
  id: string;
  label: string;
  cost: string;
  hint: string;
}[] = [
  { id: "AVBASE", label: "AVBASE", cost: "低开销", hint: "综合有码库，自带演员与发售日" },
  { id: "FANZA", label: "FANZA", cost: "中开销", hint: "商业主力（约 120 条，部分地区受限）" },
  { id: "MGS", label: "MGS", cost: "高开销", hint: "MGStage 素人/独占，需逐条拉详情" },
  { id: "SOD", label: "SOD", cost: "高开销", hint: "SOD 官网，需逐条拉详情核对" },
  { id: "DAHLIA", label: "DAHLIA", cost: "中开销", hint: "DAHLIA 官网，需拉详情" },
  { id: "FALENO", label: "FALENO", cost: "中开销", hint: "FALENO 官网，需拉详情" },
  { id: "AVE", label: "AVE", cost: "中开销", hint: "AV Entertainments，需拉详情" },
  { id: "DUGA", label: "DUGA", cost: "低条数", hint: "每次最多返回 3 条" },
  { id: "JavBus", label: "JavBus", cost: "高开销", hint: "关键词偏标题命中且需拉详情，开销较高" },
  { id: "JAV321", label: "JAV321", cost: "有限", hint: "偏精确番号，演员搜索覆盖较少" },
  { id: "MadouQu", label: "MadouQu", cost: "中开销", hint: "麻豆/中文区" },
];
export type SubtitleCandidate = {
  id: string;
  title: string;
  source_note?: string;
  downloads?: number | null;
  likes?: number;
  dislikes?: number;
  ratings?: string[];
  match?: string;
};
export type SubtitleJob = {
  id: string;
  video_path: string;
  language: string;
  state: string;
  message?: string;
  target?: string;
  search_query?: string;
  events?: { at?: string | number; message?: string }[];
  candidates: SubtitleCandidate[];
  can_download?: boolean;
  can_reset?: boolean;
};
export type SubtitleList = { language: string; items: SubtitleJob[] };
export const languages: Record<string, string> = {
  "zh-CN": "简体中文",
  "zh-TW": "繁体中文",
  en: "英语",
  ja: "日语",
};
