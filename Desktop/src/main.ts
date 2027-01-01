import "./styles/theme.css";
import { DesktopIpcClient } from "./bridge";
import { mountPanelWindow } from "./windows/panel/panel_view";
import { resolvePanelTab } from "./windows/panel/panel_controller";
import { mountPetWindow } from "./windows/pet/pet_view";

export type WindowKind = "pet" | "panel";
export { resolvePanelTab };

export function resolveWindowKind(search: string = window.location.search): WindowKind {
  const params = new URLSearchParams(search);
  const raw = (params.get("window") ?? "pet").trim().toLowerCase();
  if (raw === "panel") {
    return "panel";
  }
  return "pet";
}

async function bootstrap(): Promise<void> {
  const container = document.getElementById("app");
  if (!container) {
    return;
  }
  const ipc = new DesktopIpcClient();
  const kind = resolveWindowKind();

  if (kind === "panel") {
    await mountPanelWindow(container, ipc, {
      initialTab: resolvePanelTab(),
    });
  } else {
    await mountPetWindow(container, ipc);
  }
}

if (typeof document !== "undefined") {
  void bootstrap();
}
