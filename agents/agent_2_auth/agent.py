"""
Agent 2: Authenticity & Oracle.

Takes a `Snapshot`, returns an `AuthProof`. The cryptography in `tools.py`
(TLS proof, certificate chain verification, multi-fetch consensus, Merkle
aggregation) is untouched -- only the data contract changed.

Previously this read a flat dict with keys (`snapshot['sha256']`,
`snapshot['url']`, `snapshot['source']`) that Agent 1 never produced: Agent 1
emitted a nested `EventEnvelope` with the content at `payload.hashes.sha256`.
The two halves had never been run together.
"""

from __future__ import annotations

from typing import Any, Sequence
from urllib.parse import urlparse

from agents.agent_2_auth import tools
from seraphs.models import AuthBatch, AuthProof, Snapshot, now_utc


class AuthenticityAgent:
    """Agent 2: Authenticity & Oracle"""

    def __init__(self, consensus_threshold: float = 0.6):
        self.consensus_threshold = consensus_threshold
        print(f"[INFO] Agent 2 initialized (consensus threshold: {consensus_threshold})")

    def verify_snapshot(self, snapshot: Snapshot) -> AuthProof:
        """Verify authenticity of a snapshot."""
        url = snapshot.url
        content_hash = snapshot.sha256

        print(f"\n[INFO] Verifying: {snapshot.snapshot_id}")
        print(f"  Source: {snapshot.source}")
        print(f"  URL: {url}")

        tls_proof_result = tools.tls_proof(url, content_hash)
        cert_result = tools.cert_chain_verify(url)
        # The snapshot we just fetched is sample one. One extra request, not three.
        # Only html re-reads to the same text we stored; pdf and rss are reformatted on
        # ingest, so comparing them would report a mismatch every time.
        consensus_result = tools.multi_fetch_consensus(
            url, n=1, known_text=snapshot.text if snapshot.type == "html" else None)

        domain = urlparse(url).hostname or ""  # netloc keeps the port, which DNS rejects
        dns_result = tools.dns_verification(domain)
        auth_check = tools.domain_authenticity_check(domain)

        timestamp_result = tools.timestamp_proof(content_hash)
        witness = tools.compute_witness(url, content_hash.encode())

        hitl_required = self._should_escalate_to_hitl(
            consensus_result, tls_proof_result, auth_check
        )
        confidence = self._calculate_confidence(
            consensus_result, tls_proof_result, cert_result, auth_check
        )

        proof = AuthProof(
            snapshot_id=snapshot.snapshot_id,
            sha256=content_hash,
            verified=tls_proof_result["verified"] and cert_result["valid"],
            confidence=confidence,
            hitl_required=hitl_required,
            tls_proof=tls_proof_result,
            certificate=cert_result,
            consensus=consensus_result,
            dns=dns_result,
            domain_check=auth_check,
            timestamp=timestamp_result,
            witness=witness,
            verified_at=now_utc(),
        )

        print(
            f"[SUCCESS] Verified: {proof.verified}, "
            f"Confidence: {confidence}, HITL: {hitl_required}"
        )
        return proof

    def _calculate_confidence(self, consensus, tls_proof, cert, domain_check) -> float:
        score = 0.0
        if consensus.get("conclusive", True):
            score += consensus["consensus_score"] * 0.4
        else:
            # Nothing corroborated the snapshot -- the re-read failed. Half
            # credit, not full: a single sample cannot agree with itself, and
            # scoring it 1.0 would claim corroboration that was never obtained.
            score += 0.2
        if tls_proof["verified"]:
            score += 0.3
        if cert["valid"]:
            score += 0.2
        if domain_check["is_legitimate"]:
            score += 0.1
        return round(score, 2)

    def _should_escalate_to_hitl(self, consensus, tls_proof, domain_check) -> bool:
        """What a human is asked to look at.

        Low consensus is REPORTED but no longer escalates on its own. It used to,
        and on live data that meant every dynamic regulator page sat at
        `hitl_required: True` permanently -- a queue nobody can clear is a queue
        nobody reads, which costs more than the check was worth. A disagreement
        between two reads of the same page is still recorded in the proof and is
        still a real signal; it is now an input to confidence rather than a trigger.

        TLS failure and a suspicious domain do still escalate. Those have one
        correct answer and a failure means the content's provenance is unknown.
        """
        if consensus.get("conclusive") and consensus["consensus_score"] < self.consensus_threshold:
            # Two reads of the same URL disagreed on their EXTRACTED TEXT (not on
            # raw bytes, which never match on an ASP.NET page). Worth logging.
            print(f"[WARNING] Content differed between reads ({consensus['consensus_score']}) "
                  f"-- recorded, not escalated")
        if not tls_proof["verified"]:
            print("[WARNING] HITL escalation: TLS failed")
            return True
        if domain_check["risk_score"] > 0.7:
            print("[WARNING] HITL escalation: Suspicious domain")
            return True
        return False

    def verify_batch(self, snapshots: Sequence[Snapshot]) -> AuthBatch:
        """Verify a batch and aggregate the hashes into one Merkle root."""
        print(f"\n[INFO] Verifying batch of {len(snapshots)} snapshots...")

        proofs: list[AuthProof] = []
        failures: list[dict[str, Any]] = []
        leaf_hashes: list[str] = []

        for snapshot in snapshots:
            try:
                proofs.append(self.verify_snapshot(snapshot))
                # Only hashes we actually verified go into the tree. Adding a
                # failed snapshot's hash would put an unverified leaf under a
                # root the system presents as proof.
                leaf_hashes.append(snapshot.sha256)
            except Exception as exc:
                print(f"[ERROR] Verification failed for {snapshot.snapshot_id}: {exc}")
                failures.append({
                    "snapshot_id": snapshot.snapshot_id,
                    "error": str(exc),
                    "hitl_required": True,
                })

        merkle_result = tools.merkle_aggregate(leaf_hashes)

        batch = AuthBatch(
            merkle_root=merkle_result["merkle_root"],
            proofs=proofs,
            failures=failures,
        )

        print("\n[SUCCESS] Batch verification complete:")
        print(f"  Total: {len(snapshots)}")
        print(f"  Verified: {sum(1 for p in proofs if p.verified)}")
        print(f"  Require HITL: {sum(1 for p in proofs if p.hitl_required)}")
        print(f"  Failed: {len(failures)}")

        return batch
