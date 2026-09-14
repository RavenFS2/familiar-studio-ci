import { useState } from "react";
import { DownloadIcon, Loader2Icon, TriangleAlertIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useCloudArtifactPreview } from "@/hooks/useCloudWorkflows";
import { downloadCloudArtifact, type CloudArtifact } from "@/lib/cloudWorkflowsApi";
import { cloudQueryErrorCopy } from "@/lib/cloudWorkflowDisplay";

export function CloudArtifactPanel({
  projectId,
  taskId,
  artifact,
}: {
  projectId: string;
  taskId: string;
  artifact: CloudArtifact;
}) {
  const [open, setOpen] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [downloading, setDownloading] = useState(false);
  const preview = useCloudArtifactPreview(projectId, taskId, artifact.id, open);

  async function onDownload() {
    setDownloadError(null);
    setDownloading(true);
    try {
      await downloadCloudArtifact(projectId, taskId, artifact.id);
    } catch (error) {
      setDownloadError(cloudQueryErrorCopy(error, "Couldn't download the patch."));
    } finally {
      setDownloading(false);
    }
  }

  return (
    <article
      className="rounded-lg border border-border p-3"
      data-testid="cloud-artifact"
      data-artifact-id={artifact.id}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h4 className="font-medium text-ui">{artifact.kind}</h4>
          <p className="text-sm text-muted-foreground">
            {artifact.media_type} · {artifact.byte_size} bytes
            {artifact.base_commit ? ` · base ${artifact.base_commit.slice(0, 8)}` : ""}
            {artifact.checksum ? ` · checksum ${artifact.checksum.slice(0, 12)}` : ""}
          </p>
        </div>
        <div className="flex gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="cloud-artifact-preview-toggle"
            onClick={() => setOpen((value) => !value)}
            aria-expanded={open}
          >
            {open ? "Hide preview" : "Preview"}
          </Button>
          <Button
            type="button"
            size="sm"
            data-testid="cloud-artifact-download"
            onClick={() => void onDownload()}
            disabled={downloading}
          >
            {downloading ? (
              <Loader2Icon className="size-4 animate-spin" />
            ) : (
              <DownloadIcon className="size-4" />
            )}
            Download patch
          </Button>
        </div>
      </div>
      {downloadError && (
        <p role="alert" className="mt-2 text-sm text-destructive">
          {downloadError}
        </p>
      )}
      {open && (
        <div className="mt-3" data-testid="cloud-artifact-preview">
          {preview.isLoading ? (
            <p className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2Icon className="size-4 animate-spin" />
              Loading bounded preview…
            </p>
          ) : preview.isError ? (
            <p role="alert" className="flex items-center gap-2 text-sm text-destructive">
              <TriangleAlertIcon className="size-4" />
              Couldn’t load preview.
            </p>
          ) : (
            <>
              <pre
                aria-label="Bounded patch preview"
                className="max-h-80 overflow-auto rounded-md bg-muted p-3 text-sm whitespace-pre-wrap"
              >
                {preview.data?.content ?? ""}
              </pre>
              {preview.data?.truncated && (
                <p
                  className="mt-1 text-sm text-muted-foreground"
                  data-testid="cloud-preview-truncated"
                >
                  Preview is truncated. Download the patch for the full file.
                </p>
              )}
            </>
          )}
        </div>
      )}
    </article>
  );
}
