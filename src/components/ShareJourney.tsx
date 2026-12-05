import { useEffect, useRef, useState } from "react";
import { Copy, Download, RotateCcw } from "lucide-react";
import { download } from "../lib/images";
import { IphoneBanner } from "./IphoneBanner";
import {
  openCustomerLink,
  recordShareEvent,
  saveInstagramProfile,
  submitShareProof,
  type ProofProgress,
  type ShareProof,
} from "../lib/customerJourney";

const filename = "SKY-Aasai-Ammavasai-Offer.jpg";
const caption = "SKY Aasai Ammavasai Offer! ✨ Celebrating with SKY Mobile & Electronics @skymobileandelectronics";
const platforms = [
  { id: "whatsapp", share: "Share on WhatsApp", proof: "Upload WhatsApp Status screenshot", url: "https://wa.me/" },
  { id: "more", share: "Open share sheet", proof: "Upload a share screenshot (other app)", url: "" },
  { id: "instagram", share: "Share on Instagram", proof: "Upload Instagram post screenshot", url: "https://www.instagram.com/" },
] as const;
type ShareAttempt = {
  id: ShareProof;
  left: boolean;
  returned: boolean;
  complete: boolean;
};

export function ShareJourney({
  token,
  poster,
  handle,
  profileSaved = false,
  customerName,
  branchName,
  rewardLabel,
  proofStatus,
  giftClaimed,
  onRetake,
}: {
  token: string;
  poster: Blob;
  handle: string;
  profileSaved?: boolean;
  customerName?: string;
  branchName?: string;
  rewardLabel?: string;
  proofStatus?: ProofProgress;
  giftClaimed?: boolean;
  onRetake?: () => void;
}) {
  const [instagram, setInstagram] = useState(handle);
  const [ready, setReady] = useState(profileSaved);
  const [preview, setPreview] = useState("");
  const [busy, setBusy] = useState(false);
  const [proofs, setProofs] = useState<Partial<Record<ShareProof, true>>>({});
  const [serverProofs, setServerProofs] = useState<ProofProgress | undefined>(proofStatus);
  const [claimed, setClaimed] = useState(Boolean(giftClaimed));
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const shareAttempt = useRef<ShareAttempt | null>(null);
  const queue = useRef<Promise<unknown>>(Promise.resolve());
  function enqueue<T>(action: () => Promise<T>) {
    const job = queue.current.then(action);
    queue.current = job.catch(() => {});
    return job;
  }

  useEffect(() => {
    const url = URL.createObjectURL(poster);
    setPreview(url);
    return () => URL.revokeObjectURL(url);
  }, [poster]);

  useEffect(() => {
    function visibility() {
      const attempt = shareAttempt.current;
      if (!attempt) return;
      if (document.hidden) attempt.left = true;
      else if (attempt.left && !attempt.returned) {
        attempt.returned = true;
        if (attempt.complete && attempt.id !== "more")
          void enqueue(() => recordShareEvent(token, `returned_${attempt.id}`))
            .catch(() => setError("The return from sharing could not be recorded."));
      }
    }
    document.addEventListener("visibilitychange", visibility);
    return () => document.removeEventListener("visibilitychange", visibility);
  }, [token]);

  async function share(platform: typeof platforms[number]) {
    if (busy) return;
    setBusy(true);
    setError("");
    const attempt: ShareAttempt = { id: platform.id, left: false, returned: false, complete: false };
    shareAttempt.current = attempt;
    void enqueue(() => recordShareEvent(token, `share_opened_${platform.id}`)).catch((reason: Error) => setError(reason.message));
    const file = new File([poster], filename, { type: poster.type || "image/jpeg" });
    try {
      if (navigator.canShare?.({ files: [file] }) && navigator.share) {
        await navigator.share({ title: "My SKY Aasai Ammavasai offer poster", text: caption, files: [file] });
        if (platform.id !== "more")
          await enqueue(() => recordShareEvent(token, `shared_${platform.id}`));
        setNotice("After posting, upload a screenshot below.");
      } else {
        download(poster, filename);
        if (platform.url) window.open(platform.url, "_blank", "noopener,noreferrer");
        setNotice("Poster downloaded. Share it from your app, then upload a screenshot.");
      }
    } catch (reason) {
      if ((reason as Error).name !== "AbortError") setError((reason as Error).message);
    } finally {
      attempt.complete = true;
      if (attempt.returned && attempt.id !== "more")
        void enqueue(() => recordShareEvent(token, `returned_${attempt.id}`)).catch((reason: Error) => setError(reason.message));
      setBusy(false);
    }
  }

  async function proof(platform: ShareProof, file?: File) {
    if (!file) return;
    setBusy(true);
    setError("");
    try {
      await enqueue(() => submitShareProof(token, platform, file));
      setProofs((previous) => ({ ...previous, [platform]: true }));
      setNotice("Screenshot received.");
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function copyShareCaption() {
    try {
      await navigator.clipboard.writeText(caption);
      setNotice("Caption copied! Paste it when posting your poster.");
    } catch {
      setNotice(caption);
    }
  }

  async function refreshStatus() {
    setBusy(true);
    setError("");
    try {
      const latest = await openCustomerLink(token);
      setServerProofs(latest.proofs);
      setClaimed(Boolean(latest.gift_claimed));
      setNotice(latest.proofs?.ready ? "All required shares verified! Show your pass at the counter." : "Verification status updated.");
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(false);
    }
  }

  function statusFor(id: ShareProof) {
    if (id === "whatsapp") return serverProofs?.whatsapp_status;
    if (id === "instagram") return serverProofs?.instagram_screenshot || serverProofs?.instagram_follow;
    return serverProofs?.more_screenshot;
  }

  return (
    <section className="phone-card review-card">
      {rewardLabel && (
        <div className="journey-gift-pill">🎁 Your Prize: {rewardLabel}</div>
      )}
      <h1 className="phone-title">
        {ready
          ? customerName ? `Share your poster, ${customerName.split(" ")[0]}` : "Share your poster"
          : "Your Instagram ID"}
      </h1>
      {(serverProofs?.ready || claimed) && rewardLabel && (
        <div className="journey-pass">
          <b>{claimed ? "✅ Gift Collected" : "🔓 Gift Unlocked — Ready to Collect!"}</b>
          <span>
            {customerName || "Customer"} · {rewardLabel}
            {branchName ? ` · SKY ${branchName}` : ""}
          </span>
        </div>
      )}
      {preview && <img className="journey-poster" src={preview} alt="Your Aasai Ammavasai offer poster" />}
      {ready && (
        <div className="journey-toolbar">
          <button type="button" className="journey-tool-btn" onClick={() => download(poster, filename)}>
            <Download size={15} aria-hidden="true" /> Download
          </button>
          <button type="button" className="journey-tool-btn" onClick={() => void copyShareCaption()}>
            <Copy size={15} aria-hidden="true" /> Copy caption
          </button>
          {onRetake && (
            <button type="button" className="journey-tool-btn" onClick={onRetake}>
              <RotateCcw size={15} aria-hidden="true" /> Retake
            </button>
          )}
        </div>
      )}
      {!ready ? (
        <form onSubmit={async (event) => {
          event.preventDefault();
          setBusy(true);
          setError("");
          try {
            await saveInstagramProfile(token, instagram.trim());
            setReady(true);
          } catch (reason) { setError((reason as Error).message); }
          finally { setBusy(false); }
        }}>
          <label htmlFor="journey-instagram">Instagram ID</label>
          <div className="phone-field">
            <span aria-hidden="true">@</span>
            <input id="journey-instagram" value={instagram} onChange={(event) => setInstagram(event.target.value)} maxLength={31} required />
          </div>
          <button className="spin-button phone-continue" disabled={busy}>Continue to sharing</button>
        </form>
      ) : (
        <>
          {platforms.map((platform) => {
            const st = statusFor(platform.id);
            return (
              <div key={platform.id} className="journey-share-option">
                <button type="button" className="spin-button" disabled={busy} onClick={() => void share(platform)}>{platform.share}</button>
                <label htmlFor={`journey-proof-${platform.id}`}>{platform.proof}</label>
                <input id={`journey-proof-${platform.id}`} className="journey-file-input" type="file" accept="image/jpeg,image/png,image/webp" disabled={busy} onChange={(event) => {
                  void proof(platform.id, event.currentTarget.files?.[0]);
                  event.currentTarget.value = "";
                }} />
                {(proofs[platform.id] || st) && (
                  <span className={`proof-status-pill ${st === "verified" ? "ok" : st === "rejected" ? "bad" : ""}`}>
                    {st === "verified"
                      ? "✓ Verified by SKY"
                      : st === "rejected"
                        ? "✕ Please upload a clearer screenshot"
                        : "Screenshot received"}
                  </span>
                )}
              </div>
            );
          })}
          {(Object.keys(proofs).length > 0 || serverProofs?.whatsapp_status || serverProofs?.instagram_follow) && (
            <button type="button" className="text-button" disabled={busy} onClick={() => void refreshStatus()}>
              Check verification status
            </button>
          )}
          <IphoneBanner />
        </>
      )}
      {notice && <p role="status" className="phone-help">{notice}</p>}
      {error && <p role="alert" className="phone-help phone-help-error">{error}</p>}
    </section>
  );
}
