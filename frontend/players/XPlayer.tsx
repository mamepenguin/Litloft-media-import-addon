"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { ExternalLink } from "lucide-react";

import { VideoPlayer } from "@/components/VideoPlayer";
import type { LoftEmbedProps } from "@/components/loft/types";

export default function XPlayer({
  fileId,
  url,
  onMediaController,
  mediaSessionMetadata,
  initialTime,
  durationHint,
  onEnded,
  posterUrl,
}: LoftEmbedProps) {
  const t = useTranslations("mediaImport.player");
  const [failedFileId, setFailedFileId] = useState<string | null>(null);

  if (failedFileId === fileId) {
    return (
      <div className="flex w-full flex-col items-center justify-center rounded-xl bg-bg-card py-16">
        <ExternalLink size={48} className="mb-4 text-text-muted" />
        <p className="text-sm">{t("xPlaybackFailed")}</p>
        <a
          href={url}
          target="_blank"
          rel="noopener noreferrer"
          className="mt-4 text-sm text-accent-cta hover:underline"
        >
          {url}
        </a>
      </div>
    );
  }

  return (
    <VideoPlayer
      videoId={fileId}
      src={`/api/addons/media_import/files/${fileId}/stream`}
      title={mediaSessionMetadata?.title}
      subtitleText={mediaSessionMetadata?.artist}
      initialTime={initialTime}
      duration={durationHint}
      onEnded={onEnded}
      onMediaController={onMediaController}
      posterUrl={posterUrl}
      onError={() => setFailedFileId(fileId)}
    />
  );
}
