import { useEffect, useMemo, useState } from "react";

export function Congratulations({
  poster,
  rewardLabel,
  customerName,
  branchName,
}: {
  poster: Blob;
  rewardLabel?: string;
  customerName?: string;
  branchName?: string;
}) {
  const posterUrl = useMemo(() => URL.createObjectURL(poster), [poster]);
  useEffect(() => () => URL.revokeObjectURL(posterUrl), [posterUrl]);
  const [confetti, setConfetti] = useState(true);
  useEffect(() => {
    const t = setTimeout(() => setConfetti(false), 5000);
    return () => clearTimeout(t);
  }, []);

  return (
    <section className="phone-card congrats-card">
      {confetti && <div className="confetti-shower" aria-hidden="true" />}
      <h1 className="congrats-title">Congratulations!</h1>
      {customerName && (
        <p className="congrats-name">{customerName.split(" ")[0]}</p>
      )}
      {rewardLabel && (
        <div className="congrats-reward">
          <span className="congrats-reward-icon">🎁</span>
          <span>Your Prize: <strong>{rewardLabel}</strong></span>
        </div>
      )}
      {posterUrl && (
        <img
          src={posterUrl}
          alt="Your festive poster"
          className="congrats-poster"
        />
      )}
      <div className="congrats-claim">
        <p>Show this screen at the counter to claim your gift!</p>
        {branchName && <p className="congrats-branch">SKY {branchName}</p>}
      </div>
    </section>
  );
}
