import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Check, ChevronDown, Copy, MessageCircle, QrCode, ScanLine, Upload, X } from "lucide-react";
import skyLogo from "../assets/brand/sky.webp";
import errorSound from "../assets/rewards/error.mp3";
import { motion, useAnimationControls } from "motion/react";
import {
  ApiError,
  PHONE_PATTERN,
  STUDIO_API,
  checkPurchase,
  scanInvoice,
  fetchManagerBranches,
  imeiValid,
  trackSent,
  type BranchOption,
} from "../lib/backend";
import {
  extractInvoice,
  luhnImeis,
  checkSharpness,
} from "../lib/invoiceScan";
import { initialBranches, saveBranches } from "../lib/branches";
import { Festive } from "./Festive";
import { VilakkuLamp } from "./VilakkuLamp";
const ImeiScanner = lazy(() => import("./ImeiScanner"));
// Loaded up front so the sound plays the moment a check fails.
const errorAudio = typeof Audio === "undefined" ? null : new Audio(errorSound);
// Text inside a PDF can't be blurry; recorded as a clearly sharp score.
// Only purchases of at least this much get a spin link. Kept in sync with
// MIN_BILL in backend/mirrors/serializers.py.
const MIN_BILL = 10_000;
const MISMATCH = "Data mismatch";
const EMPTY = {
  name: "",
  phone: "",
  email: "",
  product: "",
  imei: "",
  invoice: "",
  bill: "",
};
// First screen in the store: the manager records a purchase, and once it
// checks out sends the customer their spin link on WhatsApp.
export function ManagerIntake() {
  const [branches, setBranches] = useState<BranchOption[]>(initialBranches);
  const [error, setError] = useState("");
  const [form, setForm] = useState(EMPTY);
  const [selectedBranch, setSelectedBranch] = useState(() => {
    try {
      return (new URLSearchParams(location.search).get("branch") ?? "").trim().toLowerCase();
    } catch {
      return "";
    }
  });
  const [branchSearch, setBranchSearch] = useState("");
  const [branchOpen, setBranchOpen] = useState(false);
  const [imeiOptions, setImeiOptions] = useState<string[]>([]);
  const [copied, setCopied] = useState(false);
  const [showQr, setShowQr] = useState(false);
  const branchRef = useRef<HTMLDivElement>(null);
  const branch = branches.find((b) => b.slug === selectedBranch) ?? null;
  const filteredBranches = useMemo(() => {
    const q = branchSearch.trim().toLowerCase();
    if (!q) return branches;
    return branches.filter((b) => b.name.toLowerCase().includes(q) || b.slug.includes(q));
  }, [branchSearch, branches]);
  // Close dropdown or dialog on outside click / Escape
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (branchRef.current && !branchRef.current.contains(e.target as Node))
        setBranchOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setBranchOpen(false);
        setBelowMinimum(false);
      }
    };
    document.addEventListener("mousedown", handler);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", handler);
      document.removeEventListener("keydown", onKey);
    };
  }, []);
  const [image, setImage] = useState<File | null>(null);
  const [scanning, setScanning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [stage, setStage] = useState("Checking…");
  const [filling, setFilling] = useState(false);
  // The invoice is a phone's: it carries a 15-digit IMEI to fill and check.
  const [hasImei, setHasImei] = useState(false);
  const [belowMinimum, setBelowMinimum] = useState(false);
  const [link, setLink] = useState(() => {
    try { return sessionStorage.getItem("sky-last-link") ?? ""; } catch { return ""; }
  });
  const [sent, setSent] = useState(false);
  const shake = useAnimationControls();
  const fail = useCallback(
    (message: string) => {
      setError(message);
      if (errorAudio) {
        errorAudio.currentTime = 0;
        void errorAudio.play().catch(() => {});
      }
      void shake.start({
        x: [0, -10, 10, -7, 7, -3, 0],
        transition: { duration: 0.45 },
      });
    },
    [shake],
  );
  useEffect(() => {
    let live = true;
    fetchManagerBranches()
      .then((list) => {
        if (!live) return;
        setBranches(list);
        saveBranches(list);
      })
      .catch((e: ApiError) => {
        if (!live) return;
        // The built-in list still works; the server is checked again on submit.
        console.warn(e.message);
      });
    return () => {
      live = false;
    };
  }, [fail]);
  // Any edit means the sent link no longer matches what was checked.
  function change(field: keyof typeof EMPTY, value: string) {
    setForm((f) => ({ ...f, [field]: value }));
    setLink("");
    setSent(false);
    setError("");
  }
  const onScan = useCallback((imei: string) => {
    setForm((f) => ({ ...f, imei }));
    setScanning(false);
    setLink("");
    setError("");
    navigator.vibrate?.(120);
  }, []);
  // One reading per file: Check reuses what the upload already read.
  const scan = useRef<{
    file: File;
    result: Promise<{ text: string; sharpness: number; scan: string }>;
  } | null>(null);
  function readFile(file: File) {
    if (scan.current?.file !== file) {
      // Blurry photos are refused here; Django reads the rest.
      const result = (async () => {
        const sharpness = await checkSharpness(file);
        const { scan, text } = await scanInvoice(file);
        return { text, sharpness, scan };
      })();
      scan.current = { file, result };
    }
    return scan.current.result;
  }
  const selection = useRef(0);
  async function pick(file: File | null) {
    const current = ++selection.current;
    setImage(file);
    setForm(EMPTY);
    setHasImei(false);
    setImeiOptions([]);
    setLink("");
    setCopied(false);
    setShowQr(false);
    setError("");
    if (!file) return;
    setFilling(true);
    try {
      const { text } = await readFile(file);
      if (current !== selection.current) return;
      const found = extractInvoice(text);
      const phoneImeis = luhnImeis(text);
      setHasImei(phoneImeis.length > 0);
      setImeiOptions(phoneImeis);
      if (!selectedBranch && found.storePhones?.length) {
        const matched = branches.find(
          (b) => b.phone && found.storePhones!.includes(b.phone.replace(/\D/g, "").slice(-10)),
        );
        if (matched) setSelectedBranch(matched.slug);
      }
      setForm({
        name: found.name ?? "",
        phone: found.phone ?? "",
        email: found.email ?? "",
        product: found.product ?? "",
        imei: phoneImeis[0] ?? "",
        invoice: found.invoice ?? "",
        bill: found.bill ?? "",
      });
    } catch (e) {
      if (current !== selection.current) return;
      scan.current = null;
      fail((e as Error).message);
    } finally {
      if (current === selection.current) setFilling(false);
    }
  }
  function problem() {
    if (!form.name.trim()) return "Enter the customer name.";
    if (!PHONE_PATTERN.test(form.phone))
      return "Enter a valid 10-digit mobile number.";
    if (form.email.trim() && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(form.email.trim())) return "Enter a valid mail ID or leave it blank.";
    if (!form.product.trim()) return "Enter the product details.";
    if (form.imei && !imeiValid(form.imei)) return "This IMEI number is not valid.";
    if (!form.invoice.trim()) return "Enter the invoice number.";
    if (!selectedBranch) return "Select the branch.";
    if (!(Number(form.bill) >= 1)) return "Enter the bill value.";
    if (!image) return "Upload the invoice PDF or image.";
    if (!image.type.startsWith("image/") && image.type !== "application/pdf" && !/\.pdf$/i.test(image.name))
      return "The invoice must be an image or PDF.";
    return "";
  }
  async function check(e: React.FormEvent) {
    e.preventDefault();
    if (busy || filling) return;
    const wrong = problem();
    if (wrong) return fail(`${MISMATCH}: ${wrong}`);
    if (Number(form.bill) < MIN_BILL) {
      fail("");
      return setBelowMinimum(true);
    }
    setBusy(true);
    setError("");
    try {
      // Reuse the original extraction so checks match the attached invoice.
      setStage("Scanning invoice…");
      const { scan: scanId, sharpness } = await readFile(image!).catch((e: Error) => {
        scan.current = null;
        throw e;
      });
      // Django compares the scan with the typed details and explains a mismatch.
      setStage("Checking…");
      const body = new FormData();
      body.append("name", form.name.trim());
      body.append("phone", form.phone);
      body.append("email", form.email.trim());
      body.append("product_details", form.product.trim());
      body.append("imei", form.imei);
      body.append("invoice_number", form.invoice.trim());
      body.append("bill_value", form.bill);
      if (selectedBranch) body.append("branch", selectedBranch);
      body.append("scan", scanId);
      body.append("blur_score", String(Math.round(sharpness)));
      const res = await checkPurchase(body);
      setLink(res.link);
      try { sessionStorage.setItem("sky-last-link", res.link); } catch {}
    } catch (err) {
      const e = err as ApiError;
      fail(
        e.status === 400
          ? `${MISMATCH}: ${e.message}`
          : e.message,
      );
    } finally {
      setBusy(false);
      setStage("Checking…");
    }
  }
  function sendWhatsapp() {
    const text = [
      `Hi ${form.name.trim()}, welcome to the SKY Aasai Ammavasai offer! ✨`,
      "SKY ஆசை அமாவாசை சிறப்புச் சலுகை வாழ்த்துகள்!",
      "Thank you for shopping at SKY Mobile & Electronics. Open your gift tracking link to spin the wheel and see your gift.",
      link,
    ].join("\n\n");
    window.open(
      `https://wa.me/91${form.phone}?text=${encodeURIComponent(text)}`,
      "_blank",
      "noopener,noreferrer",
    );
    trackSent(form.phone);
    setSent(true);
  }
  function next() {
    setForm(EMPTY);
    setImage(null);
    setHasImei(false);
    setImeiOptions([]);
    setLink("");
    setSent(false);
    setCopied(false);
    setShowQr(false);
    try { sessionStorage.removeItem("sky-last-link"); } catch {}
  }
  async function copySpinLink() {
    try {
      await navigator.clipboard.writeText(link);
      setCopied(true);
      setTimeout(() => setCopied(false), 2500);
    } catch {
      setCopied(false);
    }
  }
  const spinToken = useMemo(() => {
    if (!link) return "";
    try {
      return new URL(link, location.origin).searchParams.get("spin") ?? "";
    } catch {
      return "";
    }
  }, [link]);
  const input = (
    id: keyof typeof EMPTY,
    { prefix, ...props }: React.InputHTMLAttributes<HTMLInputElement> & { prefix?: string } = {},
  ) => (
    <div className="phone-field">
      {prefix && <span aria-hidden="true">{prefix}</span>}
      <input
        id={`m-${id}`}
        value={form[id]}
        onChange={(e) => change(id, e.target.value)}
        {...props}
      />
    </div>
  );
  const field = (
    id: keyof typeof EMPTY,
    label: string,
    props?: Parameters<typeof input>[1],
  ) => (
    <div className={id === "product" || id === "email" ? "manager-field manager-full" : "manager-field"}>
      <label htmlFor={`m-${id}`}>{label}</label>
      {input(id, props)}
    </div>
  );
  return (
    <Festive>
      {belowMinimum && (
        <div className="notice-shade" role="presentation">
          <motion.div
            className="notice-window"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="below-min-title"
            aria-describedby="below-min-text"
            initial={{ opacity: 0, scale: 0.85, y: 20 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
          >
            <span className="notice-icon" aria-hidden="true">₹</span>
            <h2 id="below-min-title">Not eligible for the spin wheel</h2>
            <p id="below-min-text">
              This bill is below ₹10,000. Only purchases of ₹10,000 or more
              qualify for the spin wheel, so a gift link cannot be sent to
              this customer.
            </p>
            <p className="notice-amount">
              Bill value: ₹{Number(form.bill).toLocaleString("en-IN")}
            </p>
            <button
              type="button"
              className="spin-button phone-continue"
              onClick={() => setBelowMinimum(false)}
              autoFocus
            >
              OK
            </button>
          </motion.div>
        </div>
      )}
      <motion.div animate={shake} className="phone-shake manager-shell">
        <motion.form
          className="phone-card manager-card"
          onSubmit={(e) => void check(e)}
          initial={{ opacity: 0, scale: 0.92, y: 30 }}
          animate={{ opacity: 1, scale: 1, y: 0 }}
          noValidate
        >
          <header className="manager-header">
            <img className="manager-logo" src={skyLogo} alt="SKY Mobile & Electronics" />
            <h1>Register a purchase</h1>
            <VilakkuLamp />
          </header>
          <section className="manager-section" aria-labelledby="customer-heading">
            <h2 id="customer-heading">Customer details</h2>
            <div className="manager-grid">
              {field("name", "Customer name", { maxLength: 80, autoComplete: "off" })}
              {field("phone", "Customer contact number", {
                prefix: "+91",
                type: "tel",
                inputMode: "numeric",
                maxLength: 10,
                onChange: (e) => change("phone", e.target.value.replace(/\D/g, "").slice(0, 10)),
              })}
              {field("email", "Mail ID (optional)", {
                type: "email",
                inputMode: "email",
                autoComplete: "off",
              })}
            </div>
          </section>
          <section className="manager-section" aria-labelledby="product-heading">
            <h2 id="product-heading">Product details</h2>
            <div className="manager-grid">
              {field("product", "Product details", { maxLength: 160 })}
              {/* Phones only: shown when the invoice carries a 15-digit IMEI, or toggled manually. */}
              {hasImei ? (
                <div className="manager-field manager-full">
                  <label htmlFor="m-imei">IMEI number</label>
                  <div className="manager-row">
                    {input("imei", {
                      maxLength: 15,
                      inputMode: "numeric",
                      placeholder: "Type or scan 15-digit IMEI",
                      onChange: (e) => change("imei", e.target.value.replace(/\D/g, "")),
                    })}
                    <button
                      type="button"
                      className="manager-scan"
                      aria-expanded={scanning}
                      onClick={() => setScanning((v) => !v)}
                    >
                      {scanning ? <X size={18} /> : <ScanLine size={18} />}
                      {scanning ? "Close" : "Scan"}
                    </button>
                  </div>
                  {imeiOptions.length > 1 && (
                    <div className="manager-imei-chips">
                      {imeiOptions.map((code) => (
                        <button
                          key={code}
                          type="button"
                          className={`imei-chip${form.imei === code ? " active" : ""}`}
                          onClick={() => change("imei", code)}
                        >
                          {code}
                        </button>
                      ))}
                    </div>
                  )}
                  {scanning && (
                    <Suspense fallback={<p className="phone-help">Opening camera…</p>}>
                      <ImeiScanner onScan={onScan} />
                    </Suspense>
                  )}
                </div>
              ) : (
                image && (
                  <div className="manager-full manager-imei-toggle-wrap">
                    <button
                      type="button"
                      className="manager-imei-toggle"
                      onClick={() => setHasImei(true)}
                    >
                      <ScanLine size={15} aria-hidden="true" /> Phone purchase? Enter or scan IMEI
                    </button>
                  </div>
                )
              )}
              {field("invoice", "Invoice number", { maxLength: 40 })}
              <div className="manager-field">
                <label id="m-branch-label" htmlFor="m-branch">Branch</label>
                <div className="branch-select" ref={branchRef}>
                  <button
                    type="button"
                    id="m-branch"
                    aria-labelledby="m-branch-label m-branch-value"
                    aria-expanded={branchOpen}
                    className="phone-field branch-trigger"
                    onClick={() => setBranchOpen((v) => !v)}
                  >
                    <span id="m-branch-value" className={branch ? "" : "branch-placeholder"}>
                      {branch ? `SKY ${branch.name}` : "Select branch"}
                    </span>
                    <ChevronDown size={16} />
                  </button>
                  {branchOpen && (
                    <div className="branch-dropdown">
                      <input
                        type="text"
                        className="branch-dropdown-search"
                        placeholder="Search branch…"
                        value={branchSearch}
                        onChange={(e) => setBranchSearch(e.target.value)}
                        autoFocus
                      />
                      <ul className="branch-dropdown-list">
                        {filteredBranches.length === 0 && (
                          <li className="branch-empty">No branches found</li>
                        )}
                        {filteredBranches.map((b) => (
                          <li key={b.slug}>
                            <button
                              type="button"
                              className={`branch-dropdown-item${b.slug === selectedBranch ? " active" : ""}`}
                              onClick={() => {
                                setSelectedBranch(b.slug);
                                setBranchOpen(false);
                                setBranchSearch("");
                                setLink("");
                                setError("");
                              }}
                            >
                              SKY {b.name}
                            </button>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              </div>
              {field("bill", "Bill value (₹)", {
                prefix: "₹",
                type: "number",
                inputMode: "decimal",
                min: 1,
                step: "0.01",
              })}
              <div className="manager-field">
                <label htmlFor="m-image">Invoice PDF</label>
                <div className="phone-field manager-file">
                  <span aria-hidden="true"><Upload size={18} /></span>
                  <span className="manager-upload-text">
                    <strong>Upload image / PDF</strong>
                    <span id="m-image-status" role="status">
                      {filling ? "Reading invoice…" : image?.name ?? "No file chosen"}
                    </span>
                  </span>
                  <input
                    id="m-image"
                    type="file"
                    accept="application/pdf,.pdf,image/*"
                    disabled={busy}
                    aria-describedby="m-image-status"
                    onChange={(e) => {
                      if (e.target.files?.[0]) void pick(e.target.files[0]);
                      e.target.value = "";
                    }}
                  />
                </div>
              </div>
            </div>
          </section>
          <p className="phone-help phone-help-error" role="alert">
            {error}
          </p>
          {link ? (
            <div className="manager-link-panel">
              <button
                type="button"
                className="spin-button phone-continue manager-whatsapp"
                onClick={sendWhatsapp}
              >
                {sent ? <Check size={18} /> : <MessageCircle size={18} />}
                {sent ? "Send again in WhatsApp" : "Send link in WhatsApp"}
              </button>
              <div className="manager-link-actions">
                <button type="button" className="manager-aux-btn" onClick={() => void copySpinLink()}>
                  {copied ? <Check size={16} /> : <Copy size={16} />}
                  {copied ? "Copied!" : "Copy gift link"}
                </button>
                {spinToken && (
                  <button
                    type="button"
                    className="manager-aux-btn"
                    aria-expanded={showQr}
                    onClick={() => {
                      setShowQr((v) => !v);
                      trackSent(form.phone);
                      setSent(true);
                    }}
                  >
                    <QrCode size={16} />
                    {showQr ? "Hide counter QR" : "Show counter QR"}
                  </button>
                )}
              </div>
              {showQr && spinToken && (
                <div className="manager-qr-box">
                  <img
                    src={`${STUDIO_API}/customers/link/${encodeURIComponent(spinToken)}/qr/`}
                    alt="Customer gift spin QR code"
                  />
                  <span>Customer can scan this screen to spin right now</span>
                </div>
              )}
              {sent && (
                <button type="button" className="text-button" onClick={next}>
                  Next customer
                </button>
              )}
            </div>
          ) : (
            <button
              className="spin-button phone-continue"
              disabled={busy || filling}
            >
              {busy ? stage : "Check"}
            </button>
          )}
        </motion.form>
      </motion.div>
    </Festive>
  );
}
