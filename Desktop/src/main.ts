import "./styles/theme.css";
import { DesktopIpcClient } from "./bridge";
import { mountPetWindow } from "./windows/pet/pet_view";
import { mountPopoverWindow } from "./windows/popover/popover_view";

export type WindowKind = "pet" | "popover" | "panel";

export function resolveWindowKind(search: string = window.location.search): WindowKind {
  const params = new URLSearchParams(search);
  const raw = (params.get("window") ?? "pet").trim().toLowerCase();
  if (raw === "popover" || raw === "panel") {
    return raw;
  }
  return "pet";
}

function mountPanelPlaceholder(container: HTMLElement): void {
  const root = document.createElement("div");
  root.className = "panel-placeholder";

  const card = document.createElement("div");
  card.className = "panel-placeholder-card";

  const title = document.createElement("h1");
  title.textContent = "MUAI 主人控制中心";

  const desc = document.createElement("p");
  desc.textContent =
    "控制中心视图（情绪透视 / 记忆审批 / 安全配置 / 脱敏日志）将在 Phase 3 装配接入。";

  card.append(title, desc);
  root.append(card);
  container.replaceChildren(root);
}

async function bootstrap(): Promise<void> {
  const container = document.getElementById("app");
  if (!container) {
    return;
  }
  const ipc = new DesktopIpcClient();
  const kind = resolveWindowKind();

  if (kind === "popover") {
    await mountPopoverWindow(container, ipc);
  } else if (kind === "panel") {
    mountPanelPlaceholder(container);
  } else {
    await mountPetWindow(container, ipc);
  }
}

if (typeof document !== "undefined") {
  void bootstrap();
}
