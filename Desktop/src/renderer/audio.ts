import {
  CANONICAL_SOUND_KEYS,
  type AssetPackManifest,
  type SoundKey,
} from "../types";

export interface AudioGateState {
  muted: boolean;
  isSleeping: boolean;
  fullscreenPaused: boolean;
  dndEnabled: boolean;
}

export interface AudioElementLike {
  volume: number;
  currentTime: number;
  play(): Promise<void> | void;
  pause(): void;
}

export type AudioFactory = (url: string) => AudioElementLike;

function joinAssetUrl(baseUrl: string, relPath: string): string {
  const cleanBase = baseUrl.replace(/\/+$/, "");
  const cleanRel = relPath.replace(/^\/+/, "");
  return cleanBase ? `${cleanBase}/${cleanRel}` : `./${cleanRel}`;
}

function defaultAudioFactory(url: string): AudioElementLike {
  if (typeof Audio === "undefined") {
    return {
      volume: 1,
      currentTime: 0,
      play() {
        return undefined;
      },
      pause() {
        return undefined;
      },
    };
  }
  const el = new Audio(url);
  el.preload = "auto";
  return el;
}

/**
 * Plays the 7 canonical WAV interaction sounds (`alert`, `bonk`, `hiss`,
 * `land`, `nom`, `nya`, `palm`) strictly gated by mute, sleep, fullscreen
 * power-save, and DND states.
 */
export class PetAudioPlayer {
  private readonly factory: AudioFactory;
  private readonly nowProvider: () => number;
  private readonly minRepeatIntervalMs: number;
  private soundUrls = new Map<SoundKey, string>();
  private lastPlayedAt = new Map<SoundKey, number>();
  private volume = 0.65;
  private gate: AudioGateState = {
    muted: false,
    isSleeping: false,
    fullscreenPaused: false,
    dndEnabled: false,
  };

  constructor(
    options: {
      audioFactory?: AudioFactory;
      nowProvider?: () => number;
      minRepeatIntervalMs?: number;
      volume?: number;
    } = {},
  ) {
    this.factory = options.audioFactory ?? defaultAudioFactory;
    this.nowProvider = options.nowProvider ?? (() => Date.now());
    this.minRepeatIntervalMs = options.minRepeatIntervalMs ?? 120;
    if (typeof options.volume === "number" && Number.isFinite(options.volume)) {
      this.volume = Math.max(0, Math.min(1, options.volume));
    }
  }

  configureFromManifest(
    manifest: AssetPackManifest,
    assetBaseUrl: string,
  ): void {
    this.soundUrls.clear();
    for (const key of CANONICAL_SOUND_KEYS) {
      const rel = manifest.sounds[key];
      if (rel) {
        this.soundUrls.set(key, joinAssetUrl(assetBaseUrl, rel));
      }
    }
  }

  setGateState(partial: Partial<AudioGateState>): void {
    this.gate = { ...this.gate, ...partial };
  }

  getGateState(): AudioGateState {
    return { ...this.gate };
  }

  setVolume(volume: number): void {
    if (Number.isFinite(volume)) {
      this.volume = Math.max(0, Math.min(1, volume));
    }
  }

  canPlay(soundKey?: SoundKey): boolean {
    if (
      this.gate.muted ||
      this.gate.isSleeping ||
      this.gate.fullscreenPaused ||
      this.gate.dndEnabled
    ) {
      return false;
    }
    if (soundKey && !this.soundUrls.has(soundKey)) {
      return false;
    }
    return true;
  }

  play(soundKey: SoundKey): boolean {
    if (!this.canPlay(soundKey)) {
      return false;
    }
    const url = this.soundUrls.get(soundKey);
    if (!url) {
      return false;
    }
    const now = this.nowProvider();
    const last = this.lastPlayedAt.get(soundKey) ?? -Infinity;
    if (now - last < this.minRepeatIntervalMs) {
      return false;
    }
    this.lastPlayedAt.set(soundKey, now);

    try {
      const el = this.factory(url);
      el.volume = this.volume;
      el.currentTime = 0;
      const result = el.play();
      if (result && typeof result.catch === "function") {
        void result.catch(() => {
          // Ignore autoplay restriction errors silently.
        });
      }
      return true;
    } catch {
      return false;
    }
  }
}
