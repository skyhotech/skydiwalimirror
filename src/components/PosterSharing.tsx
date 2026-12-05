import { useEffect, useState } from "react";
import { Check, Upload, Share2 } from "lucide-react";
import {
  submitShareProof,
  type ProofProgress,
  type ShareProof,
} from "../lib/customerJourney";

const POSTERS = [
  { src: "/posters/poster-1.webp", alt: "Aasai Ammavasai Sale — Gadgets" },
  { src: "/posters/poster-2.webp", alt: "Aasai Ammavasai Sale — Audio" },
  { src: "/posters/poster-3.webp", alt: "Aasai Ammavasai Sale — Combo Deals" },
] as const;

export function preloadPosters() {
  for (const p of POSTERS) {
    const img = new Image();
    img.src = p.src;
  }
}

type Platform = "wa" | "ig";
const PLATFORMS: { id: Platform; label: string; shareLabel: string }[] = [
  { id: "wa", label: "WhatsApp Status", shareLabel: "Share on WhatsApp" },
  { id: "ig", label: "Instagram Story", shareLabel: "Share on Instagram" },
];

function proofKey(platform: Platform, index: number): ShareProof {
  return `${platform}_poster${index + 1}` as ShareProof;
}

export function PosterSharing({
  token,
  proofStatus,
  onComplete,
}: {
  token: string;
  proofStatus?: ProofProgress;
  onComplete: () => void;
}) {
  const [uploaded, setUploaded] = useState<Record<string, boolean>>(() => {
    const init: Record<string, boolean> = {};
    if (proofStatus) {
      for (const p of PLATFORMS)
        for (let i = 0; i < 3; i++) {
          const k = proofKey(p.id, i);
          if (proofStatus[k as keyof ProofProgress]) init[k] = true;
        }
    }
    return init;
  });
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  async function sharePoster(index: number) {
    const img = POSTERS[index];
    try {
      const res = await fetch(img.src);
      const blob = await res.blob();
      const file = new File([blob], `poster-${index + 1}.webp`, { type: "image/webp" });
      if (navigator.canShare?.({ files: [file] })) {
        await navigator.share({
          title: "SKY Aasai Ammavasai Sale",
          text: "Check out these amazing deals at SKY Mobile & Electronics!",
          files: [file],
        });
      } else {
        const a = document.createElement("a");
        a.href = img.src;
        a.download = `poster-${index + 1}.webp`;
        a.click();
      }
    } catch (e) {
      if ((e as Error).name !== "AbortError") setError((e as Error).message);
    }
  }

  async function uploadProof(platform: Platform, index: number, file?: File) {
    if (!file) return;
    const key = proofKey(platform, index);
    setBusy(key);
    setError("");
    try {
      await submitShareProof(token, key, file);
      setUploaded((prev) => ({ ...prev, [key]: true }));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy("");
    }
  }

  const allDone = PLATFORMS.every((p) =>
    [0, 1, 2].every((i) => uploaded[proofKey(p.id, i)])
  );

  return (
    <section className="phone-card poster-sharing">
      <h1 className="phone-title">Share & Win!</h1>
      <p className="poster-sharing-subtitle">
        Share all 3 posters on WhatsApp Status & Instagram Story, then upload proof screenshots to continue.
      </p>

      {PLATFORMS.map((platform) => (
        <div key={platform.id} className="poster-platform-section">
          <h2 className="poster-platform-heading">
            {platform.id === "wa" ? "📱" : "📸"} {platform.label}
          </h2>
          <div className="poster-grid">
            {POSTERS.map((poster, i) => {
              const key = proofKey(platform.id, i);
              const done = uploaded[key];
              const loading = busy === key;
              return (
                <div key={key} className={`poster-card ${done ? "poster-card-done" : ""}`}>
                  <img
                    src={poster.src}
                    alt={poster.alt}
                    className="poster-thumb"
                    loading="lazy"
                  />
                  <div className="poster-actions">
                    {!done && (
                      <button
                        type="button"
                        className="poster-share-btn"
                        onClick={() => void sharePoster(i)}
                      >
                        <Share2 size={14} /> Share
                      </button>
                    )}
                    {done ? (
                      <span className="poster-done-pill">
                        <Check size={14} /> Verified
                      </span>
                    ) : (
                      <label className={`poster-upload-btn ${loading ? "poster-uploading" : ""}`}>
                        <Upload size={14} /> {loading ? "Uploading..." : "Upload Proof"}
                        <input
                          type="file"
                          accept="image/jpeg,image/png,image/webp"
                          className="sr-only"
                          disabled={loading}
                          onChange={(e) => {
                            void uploadProof(platform.id, i, e.currentTarget.files?.[0]);
                            e.currentTarget.value = "";
                          }}
                        />
                      </label>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      ))}

      {error && <p role="alert" className="phone-help phone-help-error">{error}</p>}

      <button
        type="button"
        className="spin-button phone-continue"
        disabled={!allDone}
        onClick={onComplete}
      >
        {allDone ? "Continue to Selfie" : `Upload all proofs to continue (${Object.keys(uploaded).length}/6)`}
      </button>
    </section>
  );
}
