import { ApiError, API_ORIGIN, ERRORS, MEDIA_ORIGIN, STUDIO_API, postJson, shrinkPhoto } from "./backend";
import type { Reward } from "./rewards";

export type ProofProgress = {
  instagram_post?: boolean;
  instagram_follow?: string;
  whatsapp_status?: string;
  instagram_screenshot?: string;
  more_screenshot?: string;
  google_review_opened?: boolean;
  wa_poster1?: string;
  wa_poster2?: string;
  wa_poster3?: string;
  ig_poster1?: string;
  ig_poster2?: string;
  ig_poster3?: string;
  posters_done?: boolean;
  ready?: boolean;
};

type Link = {
  name: string;
  phone: string;
  reward: string | null;
  items: Reward[];
  next: "terms" | "share" | "mirror" | "spin" | "review" | "congrats";
  instagram_id: string;
  instagram_profile_saved?: boolean;
  video_review?: boolean;
  poster: string | null;
  branch_name?: string;
  bill_value?: string | null;
  proofs?: ProofProgress;
  gift_claimed?: boolean;
};

export async function openCustomerLink(token: string): Promise<Link> {
  const response = await request(`${STUDIO_API}/customers/link/${encodeURIComponent(token)}/`);
  return response.json();
}

async function request(url: string, headers?: HeadersInit) {
  const response = await fetch(url, {
    headers,
    cache: "no-store",
    signal: AbortSignal.timeout(20_000),
  }).catch(() => { throw new ApiError(ERRORS.unreachable); });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new ApiError(data.detail || ERRORS.server, response.status);
  }
  return response;
}

export const acceptTerms = (token: string, videoReview: boolean, instagram: string) =>
  postJson("/customers/terms/", {
    token, accept: true, video_review: videoReview, instagram_id: instagram,
  }, STUDIO_API);

export async function spinLinkedPrize(token: string) {
  const result = await postJson<{ reward: string }>("/customers/spin/", { token }, STUDIO_API);
  return result.reward;
}

export const sendReview = (token: string, rating: number, review: string) =>
  postJson("/customers/review/", { token, rating, review }, STUDIO_API);

export async function retrievePoster(path: string, token: string) {
  const response = await request(MEDIA_ORIGIN + path, { Authorization: `Bearer ${token}` });
  return response.blob();
}

export async function saveLinkedPoster(token: string, phone: string, session: string, mirror: string, poster: Blob, selfie: Blob) {
  const [compactPoster, compactSelfie] = await Promise.all([shrinkPhoto(poster), shrinkPhoto(selfie)]);
  const body = new FormData();
  body.append("token", token);
  body.append("phone", phone);
  body.append("session", session);
  body.append("mirror", mirror);
  body.append("poster", compactPoster, "poster.jpg");
  body.append("selfie", compactSelfie, "selfie.jpg");
  const totalBytes = compactPoster.size + compactSelfie.size;
  const endpoint = totalBytes > 3_800_000 && API_ORIGIN ? `${API_ORIGIN}/api` : STUDIO_API;
  return postJson("/customers/", body, endpoint);
}

export const saveInstagramProfile = (token: string, handle: string) =>
  postJson<{ handle: string }>("/customers/profile/", { token, platform: "instagram", handle }, STUDIO_API);

export const recordShareEvent = (token: string, kind: string) =>
  postJson("/customers/event/", { token, kind }, STUDIO_API);

export type ShareProof = "whatsapp" | "more" | "instagram" | "wa_poster1" | "wa_poster2" | "wa_poster3" | "ig_poster1" | "ig_poster2" | "ig_poster3";

export async function submitShareProof(token: string, platform: ShareProof, file: File) {
  const compact = await shrinkPhoto(file);
  const body = new FormData();
  body.append("token", token);
  body.append("screenshot", compact, compact === file ? file.name : "screenshot.jpg");
  const endpoint = compact.size > 3_800_000 && API_ORIGIN ? `${API_ORIGIN}/api` : STUDIO_API;
  return postJson(`/customers/${platform}-proof/`, body, endpoint);
}
