import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
// `screen` must be imported: jsdom's global `window.screen` would shadow it.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import YouTubeEmbed from "../YouTubeEmbed";

// SPEC-ADDON-206: an upward swipe on the picture in Litloft's full screen
// opens the iOS player through `embed.fullscreen`.

const YT_STATE_ENDED = 0;
const YT_STATE_PLAYING = 1;
const VIDEO_ID = "M7lc1UVf-VE";
const URL_UNDER_TEST = `https://www.youtube.com/watch?v=${VIDEO_ID}`;

type PlayerEvents = {
  onReady: (e: { target: unknown }) => void | Promise<void>;
  onStateChange: (e: { data: number }) => void;
  onError: (e: { data: number }) => void;
};

let lastOptions: { playerVars: Record<string, number>; events: PlayerEvents } | null = null;

const player = {
  seekTo: vi.fn(),
  playVideo: vi.fn(),
  pauseVideo: vi.fn(),
  mute: vi.fn(),
  unMute: vi.fn(),
  isMuted: vi.fn().mockReturnValue(false),
  getCurrentTime: vi.fn().mockReturnValue(5),
  getDuration: vi.fn().mockReturnValue(600),
  getPlayerState: vi.fn().mockReturnValue(YT_STATE_PLAYING),
  getVolume: vi.fn().mockReturnValue(100),
  setVolume: vi.fn(),
  getPlaybackRate: vi.fn().mockReturnValue(1),
  setPlaybackRate: vi.fn(),
  getVideoLoadedFraction: vi.fn().mockReturnValue(0.3),
  destroy: vi.fn(),
};

vi.mock("../loadYouTubeIframeApi", () => ({
  loadYouTubeIframeApi: () =>
    Promise.resolve({
      Player: class {
        constructor(_mount: HTMLElement, options: never) {
          lastOptions = options;
          return player as never;
        }
      },
    }),
}));

vi.mock("@/lib/api", () => ({
  getWatchProgress: vi.fn().mockResolvedValue({ position: 0 }),
  saveWatchProgress: vi.fn().mockResolvedValue(undefined),
  deleteWatchProgress: vi.fn().mockResolvedValue(undefined),
}));

vi.mock("@/lib/recentlyPlayed", () => ({
  getSavedProgress: () => 0,
  saveProgress: vi.fn(),
  clearProgress: vi.fn(),
}));

vi.mock("@/components/ProfileProvider", () => ({
  useProfile: () => ({ nickname: null }),
}));

interface Shortcut {
  key: string;
  handler: () => void;
}

let shortcuts: Shortcut[] = [];

vi.mock("@/hooks/useShortcuts", () => ({
  useShortcuts: (_id: string, _label: string, entries: Shortcut[]) => {
    shortcuts = entries;
  },
}));

interface ShellWindow extends Window {
  webkit?: unknown;
  __litloftShell?: { version: number };
  __litloft?: { receive(payload: unknown): void };
}
const win = () => window as ShellWindow;
let posted: unknown[] = [];

function installShell(version: number) {
  posted = [];
  win().__litloftShell = { version };
  win().webkit = {
    messageHandlers: {
      litloft: {
        postMessage: (body: unknown) => {
          posted.push(body);
          const message = body as { type?: string; active?: boolean };
          // A shell that applies `page.immersive` answers it; without the
          // answer the page's hold waits out its timeout.
          if (message.type !== "page.immersive" || !message.active) return;
          win().__litloft?.receive({
            type: "page.immersive.applied",
            active: true,
            width: document.documentElement.clientWidth,
            height: document.documentElement.clientHeight,
          });
        },
      },
    },
  };
}

function removeShell() {
  delete win().webkit;
  delete win().__litloftShell;
  delete win().__litloft;
}

const fullscreenMessages = () =>
  posted.filter((m) => (m as { type?: string }).type === "embed.fullscreen");

/** jsdom does not construct TouchEvent; build the shape the hook reads. */
function touchEvent(
  type: "touchstart" | "touchend",
  points: Array<{ x: number; y: number }>,
): Event {
  const event = new Event(type, { bubbles: true });
  const list = points.map(({ x, y }) => ({ clientX: x, clientY: y }));
  Object.defineProperty(event, "touches", { value: type === "touchstart" ? list : [] });
  Object.defineProperty(event, "changedTouches", { value: list });
  return event;
}

function swipe(target: Element, from: { x: number; y: number }, to: { x: number; y: number }) {
  act(() => {
    target.dispatchEvent(touchEvent("touchstart", [from]));
    target.dispatchEvent(touchEvent("touchend", [to]));
  });
}

const swipeUp = (target: Element) => swipe(target, { x: 200, y: 400 }, { x: 205, y: 200 });

/** Pointer events with coordinates, which testing-library's fallback drops. */
function pointerEvent(type: string, clientX: number): Event {
  const event = new Event(type, { bubbles: true, cancelable: true });
  Object.assign(event, { clientX, clientY: 50, pointerId: 1, pointerType: "touch" });
  return event;
}

function frameOf(container: HTMLElement): HTMLElement {
  const frame = container.querySelector<HTMLElement>('[data-testid="player-frame"]');
  if (!frame) throw new Error("player frame not found");
  return frame;
}

function overlayOf(container: HTMLElement): HTMLElement {
  const overlay = container.querySelector<HTMLElement>("[data-player-gestures]");
  if (!overlay) throw new Error("gesture overlay not found");
  return overlay;
}

async function mountPlayer() {
  const utils = render(
    <YouTubeEmbed fileId="abc123456789" url={URL_UNDER_TEST} durationHint={600} />,
  );
  await waitFor(() => expect(lastOptions).not.toBeNull());
  await act(async () => {
    await lastOptions!.events.onReady({ target: player });
  });
  return utils;
}

async function enterPseudoFullscreen(container: HTMLElement) {
  await act(async () => {
    const entry = shortcuts.find((s) => s.key === "f");
    if (!entry) throw new Error("shortcut not registered: f");
    entry.handler();
    await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
  });
  expect(frameOf(container).className).toContain("fixed");
  expect(screen.getByRole("button", { name: "Exit full screen" })).toBeInTheDocument();
}

function setFullscreenElement(element: Element | null) {
  Object.defineProperty(document, "fullscreenElement", {
    configurable: true,
    get: () => element,
  });
}

beforeEach(() => {
  lastOptions = null;
  shortcuts = [];
  window.localStorage.clear();
  vi.clearAllMocks();
  player.getDuration.mockReturnValue(600);
  player.getPlayerState.mockReturnValue(YT_STATE_PLAYING);
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches: query.includes("pointer: coarse"),
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
  window.history.replaceState(null, "");
  installShell(3);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  setFullscreenElement(null);
  removeShell();
  window.localStorage.clear();
});

describe("SPEC-ADDON-206 swipe up in full screen opens the iOS player", () => {
  it.each([3, 4])(
    "I1/I2: posts exactly one embed.fullscreen with the video id and stays in full screen (shell v%i)",
    async (version) => {
      installShell(version);
      const { container } = await mountPlayer();
      await enterPseudoFullscreen(container);
      const push = vi.spyOn(window.history, "pushState");
      const back = vi.spyOn(window.history, "back").mockImplementation(() => {});
      const go = vi.spyOn(window.history, "go").mockImplementation(() => {});

      swipeUp(overlayOf(container));

      expect(fullscreenMessages()).toStrictEqual([
        { type: "embed.fullscreen", videoId: VIDEO_ID },
      ]);
      expect(frameOf(container).className).toContain("fixed");
      expect(screen.getByRole("button", { name: "Exit full screen" })).toBeInTheDocument();
      expect(push).not.toHaveBeenCalled();
      expect(back).not.toHaveBeenCalled();
      expect(go).not.toHaveBeenCalled();
    },
  );

  it("I1: posts once from native full screen too", async () => {
    const { container } = await mountPlayer();
    setFullscreenElement(frameOf(container));
    await act(async () => {
      document.dispatchEvent(new Event("fullscreenchange"));
    });

    swipeUp(overlayOf(container));

    expect(fullscreenMessages()).toStrictEqual([{ type: "embed.fullscreen", videoId: VIDEO_ID }]);
  });

  it("I1: posts once from the end screen in full screen", async () => {
    const { container } = await mountPlayer();
    await enterPseudoFullscreen(container);
    player.getPlayerState.mockReturnValue(YT_STATE_ENDED);
    await act(async () => {
      lastOptions!.events.onStateChange({ data: YT_STATE_ENDED });
    });

    swipeUp(overlayOf(container));

    expect(fullscreenMessages()).toStrictEqual([{ type: "embed.fullscreen", videoId: VIDEO_ID }]);
  });

  it("I1b: a 79 px swipe and a mostly sideways swipe post nothing; 80 px posts one", async () => {
    const { container } = await mountPlayer();
    await enterPseudoFullscreen(container);
    const overlay = overlayOf(container);

    swipe(overlay, { x: 200, y: 400 }, { x: 200, y: 321 });
    swipe(overlay, { x: 100, y: 400 }, { x: 400, y: 250 });
    expect(fullscreenMessages()).toHaveLength(0);

    swipe(overlay, { x: 200, y: 400 }, { x: 200, y: 320 });
    expect(fullscreenMessages()).toStrictEqual([{ type: "embed.fullscreen", videoId: VIDEO_ID }]);
  });

  it.each([
    ["the seek bar", () => screen.getByLabelText("Seek")],
    ["a control-bar button", () => screen.getByRole("button", { name: "Exit full screen" })],
  ])("I1b: an upward swipe starting on %s posts nothing", async (_where, target) => {
    const { container } = await mountPlayer();
    await enterPseudoFullscreen(container);
    swipeUp(overlayOf(container));
    expect(fullscreenMessages()).toHaveLength(1);

    swipeUp(target());

    expect(fullscreenMessages()).toHaveLength(1);
    expect(frameOf(container).className).toContain("fixed");
  });

  it("I1b: an upward drag in the settings sheet posts nothing", async () => {
    const { container } = await mountPlayer();
    await enterPseudoFullscreen(container);
    swipeUp(overlayOf(container));
    expect(fullscreenMessages()).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    swipeUp(screen.getByRole("button", { name: "Open in the iOS player" }));

    expect(fullscreenMessages()).toHaveLength(1);
  });

  it("I1c: while an ad plays, a swipe on the frame posts nothing; after it, the picture posts again", async () => {
    vi.useFakeTimers();
    const { container } = await mountPlayer();
    setFullscreenElement(frameOf(container));
    await act(async () => {
      document.dispatchEvent(new Event("fullscreenchange"));
    });
    swipeUp(overlayOf(container));
    expect(fullscreenMessages()).toHaveLength(1);

    player.getDuration.mockReturnValue(15);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    expect(overlayOf(container).style.pointerEvents).toBe("none");
    swipeUp(frameOf(container));
    expect(fullscreenMessages()).toHaveLength(1);

    player.getDuration.mockReturnValue(600);
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    swipeUp(overlayOf(container));
    expect(fullscreenMessages()).toHaveLength(2);
  });

  it("I1c: in YouTube-UI mode, a swipe on the frame in full screen posts nothing", async () => {
    const litloft = await mountPlayer();
    setFullscreenElement(frameOf(litloft.container));
    await act(async () => {
      document.dispatchEvent(new Event("fullscreenchange"));
    });
    swipeUp(overlayOf(litloft.container));
    expect(fullscreenMessages()).toHaveLength(1);
    litloft.unmount();
    setFullscreenElement(null);

    window.localStorage.setItem("media-import-youtube-ui", "true");
    lastOptions = null;
    const { container } = await mountPlayer();
    await waitFor(() => expect(lastOptions!.playerVars.controls).toBe(1));
    setFullscreenElement(frameOf(container));
    await act(async () => {
      document.dispatchEvent(new Event("fullscreenchange"));
    });
    expect(container.querySelector("[data-player-gestures]")).not.toBeInTheDocument();

    swipeUp(frameOf(container));

    expect(fullscreenMessages()).toHaveLength(1);
  });

  it("I3: no shell and a v2 shell post nothing and keep full screen; a v3 shell posts one", async () => {
    for (const version of [null, 2]) {
      removeShell();
      posted = [];
      if (version !== null) installShell(version);
      lastOptions = null;
      const { container, unmount } = await mountPlayer();
      await enterPseudoFullscreen(container);

      swipeUp(overlayOf(container));

      expect(posted.filter((m) => (m as { type?: string }).type === "embed.fullscreen")).toHaveLength(0);
      expect(frameOf(container).className).toContain("fixed");
      unmount();
    }

    installShell(3);
    lastOptions = null;
    const { container } = await mountPlayer();
    await enterPseudoFullscreen(container);
    swipeUp(overlayOf(container));
    expect(fullscreenMessages()).toStrictEqual([{ type: "embed.fullscreen", videoId: VIDEO_ID }]);
  });

  it("I4: outside full screen an upward swipe enters full screen and posts nothing; the next one posts", async () => {
    const { container } = await mountPlayer();
    expect(frameOf(container).className).not.toContain("fixed");

    await act(async () => {
      overlayOf(container).dispatchEvent(touchEvent("touchstart", [{ x: 200, y: 400 }]));
      overlayOf(container).dispatchEvent(touchEvent("touchend", [{ x: 205, y: 200 }]));
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    });
    await waitFor(() => expect(frameOf(container).className).toContain("fixed"));
    expect(fullscreenMessages()).toHaveLength(0);

    swipeUp(overlayOf(container));
    expect(fullscreenMessages()).toHaveLength(1);
  });

  it("I5: a swipe down still leaves full screen and posts nothing", async () => {
    const { container } = await mountPlayer();
    await enterPseudoFullscreen(container);
    swipeUp(overlayOf(container));
    expect(fullscreenMessages()).toHaveLength(1);

    swipe(overlayOf(container), { x: 200, y: 100 }, { x: 205, y: 300 });

    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Exit full screen" })).not.toBeInTheDocument(),
    );
    expect(fullscreenMessages()).toHaveLength(1);
  });

  it("I6: a held speed boost drops the swipe; after release it posts", async () => {
    const { container } = await mountPlayer();
    await enterPseudoFullscreen(container);
    vi.useFakeTimers();
    const overlay = overlayOf(container);

    await act(async () => {
      overlay.dispatchEvent(pointerEvent("pointerdown", 200));
      vi.advanceTimersByTime(500);
    });
    expect(player.setPlaybackRate).toHaveBeenCalledWith(2);
    swipeUp(overlay);
    expect(fullscreenMessages()).toHaveLength(0);

    await act(async () => {
      window.dispatchEvent(pointerEvent("pointerup", 200));
    });
    swipeUp(overlay);
    expect(fullscreenMessages()).toStrictEqual([{ type: "embed.fullscreen", videoId: VIDEO_ID }]);
  });
});
