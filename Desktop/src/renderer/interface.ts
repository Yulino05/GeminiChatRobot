import type {
  AssetKind,
  AssetPackBundle,
  AssetPackManifest,
  DesktopStateSnapshot,
  EdgeDockSide,
  TouchGesture,
  TouchZone,
} from "../types";
import type { PetAudioPlayer } from "./audio";
import type { BitmapDecodeClient } from "./decode_client";
import type { ActionStage } from "./state_machine";

/**
 * Reserved renderer kinds. `"sprite"` is the v0.8.0 Canvas implementation;
 * `"live2d"` reserves a clean plug-in slot for future Live2D integration.
 */
export type RendererKind = "sprite" | "live2d";

export interface RendererMountOptions {
  stageCanvas: HTMLCanvasElement;
  contactCanvas: HTMLCanvasElement;
  hitCanvas: HTMLCanvasElement;
  fxCanvas?: HTMLCanvasElement;
  width: number;
  height: number;
  stagePaddingTop?: number;
  stagePaddingBottom?: number;
  stagePaddingX?: number;
  dpr?: number;
  decodeClient?: BitmapDecodeClient;
  audioPlayer?: PetAudioPlayer;
  maxCacheEntries?: number;
}

export interface TriggerClipOptions {
  immediate?: boolean;
  oneShot?: boolean;
  returnClipId?: string;
}

export interface RenderMetrics {
  fps: number;
  currentClipId: string;
  currentStage: ActionStage;
  assetKind: AssetKind;
  cacheSize: number;
  cacheCapacity: number;
  paused: boolean;
  nightDim: boolean;
}

export interface PetRenderer {
  readonly kind: RendererKind;
  init(options: RendererMountOptions): Promise<void>;
  loadPack(bundle: AssetPackBundle): Promise<void>;
  applySnapshot(snapshot: DesktopStateSnapshot): void;
  triggerClip(clipId: string, options?: TriggerClipOptions): void;
  triggerFeed(foodName?: string, actionHint?: string): void;
  triggerTouch(zone: TouchZone, gesture: TouchGesture): void;
  triggerDrag(active: boolean, deltaX?: number, deltaY?: number): void;
  setEdgeDock(docked: boolean, side?: EdgeDockSide): void;
  setPaused(paused: boolean, reason?: string): void;
  setNightDim(enabled: boolean): void;
  setHoverFocus?(normX: number, normY: number, active: boolean): void;
  setStrollState?(
    active: boolean,
    facingLeft: boolean,
    bouncedSide?: "left" | "right" | "top" | "bottom" | null,
  ): void;
  applyImpulse(vx: number, vy: number, squash?: number): void;
  sampleHitAlpha(stageX: number, stageY: number): number;
  getHeadAnchorY?(): number;
  getLoadedManifest?(): AssetPackManifest;
  noteInteraction?(): void;
  setOnAmbientClip?(handler: ((clipId: string) => void) | null): void;
  getMetrics(): RenderMetrics;
  dispose(): void;
}
