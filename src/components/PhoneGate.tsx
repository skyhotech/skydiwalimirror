import { useEffect, useMemo, useState } from "react";
import { Check, MapPin, Search, ShieldCheck } from "lucide-react";
import skyLogo from "../assets/brand/sky.webp";
import { AnimatePresence, motion, useAnimationControls } from "motion/react";
import {
  BRANCH,
  BRANCH_PRESET,
  type BranchOption,
  PHONE_PATTERN,
  fetchBranch,
  fetchManagerBranches,
  registerPhone,
  setBranch,
} from "../lib/backend";
import { initialBranches, saveBranches } from "../lib/branches";
import { useStudio } from "../lib/store";
import { Fireworks } from "./Fireworks";
import { VilakkuLamp } from "./VilakkuLamp";
const PARTICLES = 18;
const item = {
  hidden: { opacity: 0, y: 18 },
  show: {
    opacity: 1,
    y: 0,
    transition: { type: "spring", stiffness: 300, damping: 24 },
  },
} as const;
function BranchPicker({ onSelect }: { onSelect: (slug: string, name: string) => void }) {
  const [query, setQuery] = useState("");
  const [branches, setBranches] = useState<BranchOption[]>(() => initialBranches());
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    let live = true;
    fetchManagerBranches()
      .then((list) => {
        if (!live) return;
        setBranches(list);
        saveBranches(list);
      })
      .catch(() => {})
      .finally(() => live && setLoading(false));
    return () => { live = false; };
  }, []);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return branches;
    return branches.filter((b) => b.name.toLowerCase().includes(q) || b.slug.includes(q));
  }, [query, branches]);

  return (
    <div className="phone-gate">
      <div className="phone-bg" aria-hidden="true">
        <div className="phone-glow" />
        <div className="phone-mandala" />
      </div>
      <motion.div
        className="phone-shake"
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ type: "spring", stiffness: 240, damping: 22 }}
      >
        <div className="phone-card branch-picker">
          <div className="phone-logo">
            <img src={skyLogo} alt="SKY Mobile & Electronics" />
          </div>
          <VilakkuLamp />
          <h1 className="phone-title">Select Your Store</h1>
          <div className="branch-search">
            <Search size={16} />
            <input
              type="text"
              placeholder="Search branch name…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              autoFocus
            />
          </div>
          <ul className="branch-list">
            {filtered.length === 0 && (
              <li className="branch-empty">No branches found</li>
            )}
            {filtered.map((b) => (
              <li key={b.slug}>
                <button
                  className="branch-item"
                  onClick={() => onSelect(b.slug, b.name)}
                >
                  <MapPin size={15} />
                  <span>SKY {b.name}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      </motion.div>
    </div>
  );
}

// First screen for every customer: one mobile number = one customer and one
// spin, checked against the backend.
export function PhoneGate() {
  const [phone, setPhone] = useState("");
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState("");
  const [branchSelected, setBranchSelected] = useState(BRANCH_PRESET);
  const [selectedName, setSelectedName] = useState("");
  // The store whose link or QR code opened the studio.
  const [branch, setBranchInfo] = useState<{ name?: string; error?: string }>({});
  useEffect(() => {
    if (!BRANCH) return;
    let live = true;
    void fetchBranch().then((b) => live && b && setBranchInfo(b));
    return () => {
      live = false;
    };
  }, [branchSelected]);

  if (!branchSelected)
    return (
      <BranchPicker
        onSelect={(slug, name) => {
          setBranch(slug);
          setSelectedName(name);
          setBranchSelected(true);
        }}
      />
    );
  const shake = useAnimationControls();
  const valid = PHONE_PATTERN.test(phone);
  const fake = phone.length === 10 && !valid;
  // Floating diyas and sparkles; positions fixed per mount.
  const particles = useMemo(
    () =>
      Array.from({ length: PARTICLES }, (_, i) => ({
        left: `${(i * 97) % 100}%`,
        size: 6 + ((i * 7) % 10),
        delay: (i * 0.73) % 6,
        duration: 7 + ((i * 3) % 6),
        diya: i % 4 === 0,
      })),
    [],
  );
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    if (!valid) {
      setError("Enter a valid 10-digit mobile number.");
      void shake.start({
        x: [0, -10, 10, -7, 7, -3, 0],
        transition: { duration: 0.45 },
      });
      return;
    }
    setBusy(true);
    setError("");
    try {
      const customer = await registerPhone(phone);
      setDone(true);
      // Let the success tick play before the studio opens.
      await new Promise((r) => setTimeout(r, 650));
      const s = useStudio.getState();
      if (customer.reward) s.setReward(customer.reward);
      s.setPhone(customer.phone);
    } catch (err) {
      setError((err as Error).message);
      void shake.start({
        x: [0, -10, 10, -7, 7, -3, 0],
        transition: { duration: 0.45 },
      });
      setBusy(false);
    }
  }
  return (
    <div className="phone-gate">
      {/* Decorations live in their own fixed, clipped layer so they never
          make the page scroll. */}
      <div className="phone-bg" aria-hidden="true">
        <div className="phone-glow" />
        <div className="phone-mandala" />
        <Fireworks />
        {particles.map((p, i) => (
          <span
            key={i}
            className={`phone-particle ${p.diya ? "phone-diya" : "phone-spark"}`}
            style={{
              left: p.left,
              width: p.size,
              height: p.size,
              animationDelay: `-${p.delay}s`,
              animationDuration: `${p.duration}s`,
            }}
          />
        ))}
      </div>
      <motion.div animate={shake} className="phone-shake">
        <motion.form
          className="phone-card"
          onSubmit={(e) => void submit(e)}
          initial="hidden"
          animate="show"
          variants={{
            hidden: { opacity: 0, scale: 0.92, y: 30 },
            show: {
              opacity: 1,
              scale: 1,
              y: 0,
              transition: {
                type: "spring",
                stiffness: 240,
                damping: 22,
                staggerChildren: 0.07,
                delayChildren: 0.15,
              },
            },
          }}
          noValidate
        >
          <motion.div className="phone-logo" variants={item}>
            <img src={skyLogo} alt="SKY Mobile & Electronics" />
            <AnimatePresence>
              {done && (
                <motion.span
                  className="phone-logo-ok"
                  initial={{ scale: 0, rotate: -90 }}
                  animate={{ scale: 1, rotate: 0 }}
                  aria-hidden="true"
                >
                  <Check size={18} />
                </motion.span>
              )}
            </AnimatePresence>
          </motion.div>
          <VilakkuLamp />
          <motion.h1 variants={item} className="phone-title">
            Celebrate Aasai Ammavasai Offer with SKY
          </motion.h1>
          {(branch.name || selectedName) && (
            <motion.p variants={item} className="phone-branch">
              📍 SKY {branch.name || selectedName}
            </motion.p>
          )}
          {branch.error && (
            <motion.p variants={item} className="phone-help-error" role="alert">
              {branch.error}
            </motion.p>
          )}
          <motion.p variants={item}>
            Enter your mobile number to take your selfie and spin for a gift.
          </motion.p>
          <motion.label variants={item} htmlFor="customer-phone">
            Mobile number
          </motion.label>
          <motion.div variants={item} className="phone-field">
            <span>+91</span>
            <input
              id="customer-phone"
              type="tel"
              inputMode="numeric"
              autoComplete="tel-national"
              placeholder="98765 43210"
              maxLength={10}
              value={phone}
              onChange={(e) => {
                setPhone(e.target.value.replace(/\D/g, "").slice(0, 10));
                setError("");
              }}
              aria-invalid={fake}
              aria-describedby="phone-help"
              autoFocus
            />
            <AnimatePresence>
              {valid && (
                <motion.span
                  className="phone-valid"
                  initial={{ scale: 0, opacity: 0 }}
                  animate={{ scale: 1, opacity: 1 }}
                  exit={{ scale: 0, opacity: 0 }}
                  aria-hidden="true"
                >
                  <Check size={18} />
                </motion.span>
              )}
            </AnimatePresence>
          </motion.div>
          <motion.p
            variants={item}
            id="phone-help"
            className={`phone-help${error || fake ? " phone-help-error" : ""}`}
            role="alert"
          >
            {error ||
              (fake
                ? "Enter a valid 10-digit mobile number."
                : "One gift per mobile number.")}
          </motion.p>
          <motion.button
            variants={item}
            className="spin-button phone-continue"
            type="submit"
            disabled={!valid || busy || Boolean(branch.error)}
            whileTap={{ scale: 0.96 }}
          >
            {done ? "Welcome!" : busy ? "Checking…" : "Proceed"}
          </motion.button>
          <motion.p variants={item} className="phone-notice">
            <ShieldCheck size={13} aria-hidden="true" /> By tapping Proceed you
            agree to a selfie — one gift per mobile number.
          </motion.p>
        </motion.form>
      </motion.div>
    </div>
  );
}
