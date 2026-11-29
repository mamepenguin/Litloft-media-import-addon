/**
 * SPEC-ADDON-199 I8: the `x` .loft player is core's VideoPlayer on Media
 * Import's stream, and a failure view when that player reports an error.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ComponentType, ReactNode } from "react";
import { act, cleanup, render, screen } from "@testing-library/react";

import type { LoftEmbedProps } from "@/components/loft/types";

// Not a literal: a missing module then fails each test, not the whole file.
const X_PLAYER = "../XPlayer";

type VideoPlayerProps = Record<string, unknown> & { onError?: () => void };

const core = vi.hoisted(() => ({ props: [] as VideoPlayerProps[] }));

vi.mock("@/components/VideoPlayer", async () => {
  const React = await import("react");
  return {
    VideoPlayer: React.forwardRef(function VideoPlayerStub(props: VideoPlayerProps, _ref) {
      core.props.push(props);
      return <div data-testid="core-video-player" />;
    }),
  };
});

const POST = "https://x.com/someone/status/1860000000000000001";

async function loadXPlayer(): Promise<ComponentType<LoftEmbedProps>> {
  return (await import(/* @vite-ignore */ X_PLAYER)).default;
}

function lastProps(): VideoPlayerProps {
  expect(core.props.length).toBeGreaterThan(0);
  return core.props[core.props.length - 1];
}

function props(overrides: Partial<LoftEmbedProps> = {}): LoftEmbedProps {
  return {
    fileId: "f1",
    url: POST,
    mediaSessionMetadata: { title: "Someone - a post", artist: "Someone" },
    initialTime: 12,
    durationHint: 34.5,
    onEnded: vi.fn(),
    onMediaController: vi.fn(),
    posterUrl: "/api/files/f1/thumbnail",
    pictureOverlay: <div data-testid="picture-overlay" /> as ReactNode,
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  core.props.length = 0;
});

describe("XPlayer (SPEC-ADDON-199 I8)", () => {
  it("renders core's VideoPlayer on the file's stream with the props it was given", async () => {
    const XPlayer = await loadXPlayer();
    const given = props();

    render(<XPlayer {...given} />);

    expect(screen.getByTestId("core-video-player")).toBeInTheDocument();
    const sent = lastProps();
    expect(sent.videoId).toBe("f1");
    expect(sent.src).toBe("/api/addons/media_import/files/f1/stream");
    expect(sent.title).toBe("Someone - a post");
    expect(sent.subtitleText).toBe("Someone");
    expect(sent.initialTime).toBe(12);
    expect(sent.duration).toBe(34.5);
    expect(sent.onEnded).toBe(given.onEnded);
    expect(sent.onMediaController).toBe(given.onMediaController);
    expect(sent.posterUrl).toBe("/api/files/f1/thumbnail");
    expect(typeof sent.onError).toBe("function");
  });

  it("does not render the picture overlay it receives", async () => {
    const XPlayer = await loadXPlayer();

    render(<XPlayer {...props()} />);

    expect(screen.queryByTestId("picture-overlay")).toBeNull();
    expect(lastProps().pictureOverlay).toBeUndefined();
  });

  it("shows the failure view with a link to the post after onError", async () => {
    const XPlayer = await loadXPlayer();
    render(<XPlayer {...props()} />);

    act(() => lastProps().onError!());

    expect(screen.queryByTestId("core-video-player")).toBeNull();
    expect(screen.getByText("This video could not be played.")).toBeInTheDocument();
    const link = screen.getByRole("link");
    expect(link).toHaveAttribute("href", POST);
    expect(link).toHaveAttribute("target", "_blank");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });

  it("stays on the failure view for the same file", async () => {
    const XPlayer = await loadXPlayer();
    const { rerender } = render(<XPlayer {...props()} />);
    act(() => lastProps().onError!());
    const rendered = core.props.length;

    rerender(<XPlayer {...props({ initialTime: 40 })} />);

    expect(screen.getByText("This video could not be played.")).toBeInTheDocument();
    expect(screen.queryByTestId("core-video-player")).toBeNull();
    expect(core.props.length).toBe(rendered);
  });

  it("starts at the player again for a different file", async () => {
    const XPlayer = await loadXPlayer();
    const { rerender } = render(<XPlayer {...props()} />);
    act(() => lastProps().onError!());

    rerender(<XPlayer {...props({ fileId: "f2" })} />);

    expect(screen.getByTestId("core-video-player")).toBeInTheDocument();
    expect(screen.queryByText("This video could not be played.")).toBeNull();
    expect(lastProps().videoId).toBe("f2");
    expect(lastProps().src).toBe("/api/addons/media_import/files/f2/stream");
  });

  it("starts at the player again on a remount of the same file", async () => {
    const XPlayer = await loadXPlayer();
    const first = render(<XPlayer {...props()} />);
    act(() => lastProps().onError!());
    first.unmount();

    render(<XPlayer {...props()} />);

    expect(screen.getByTestId("core-video-player")).toBeInTheDocument();
    expect(screen.queryByText("This video could not be played.")).toBeNull();
  });
});
