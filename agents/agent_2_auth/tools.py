"""
Agent 2: Authenticity & Oracle - Simplified Tools (No structured logging)
"""

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from typing import Dict, List
from urllib.parse import urlparse
import requests

from seraphs.resilience import CONNECT_TIMEOUT, READ_TIMEOUT, fetch_bytes


def _tls_probe(url: str) -> int:
    """Open a verified TLS connection, read the status line, download nothing.

    `stream=True` plus an immediate `close()` means the body never crosses the
    wire. `cert_chain_verify` used a plain `requests.get`, so verifying the
    certificate re-downloaded the entire page -- a second full copy of every
    document, per source, per run, purely to learn that TLS worked.

    Split connect/read timeouts for the reason everything else here has them: a
    single `timeout=10` does not bound a stalled read.
    """
    response = requests.get(
        url, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), verify=True, stream=True
    )
    try:
        return response.status_code
    finally:
        response.close()


def tls_proof(url: str, content_hash: str) -> Dict:
    """Generate TLS proof (simplified for MVP)"""
    print(f"[INFO] Generating TLS proof for: {url}")

    if urlparse(url).scheme != "https":
        # The probe succeeds over plain http; there is just no TLS in it.
        return {"verified": False, "url": url, "error": "not https",
                "timestamp": datetime.now(timezone.utc).isoformat()}

    try:
        return {
            "verified": True,
            "method": "ssl_verification",
            "url": url,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status_code": _tls_probe(url),
        }
    except Exception as e:
        print(f"[ERROR] TLS proof failed for {url}: {e}")
        return {
            "verified": False,
            "url": url,
            "error": str(e),
            "timestamp": datetime.now(timezone.utc).isoformat()
        }


def cert_chain_verify(url: str) -> Dict:
    """Verify SSL certificate"""
    if urlparse(url).scheme != "https":
        return {"valid": False, "url": url, "error": "not https"}
    try:
        _tls_probe(url)
        return {
            "valid": True,
            "url": url,
            "verified_at": datetime.now(timezone.utc).isoformat()
        }
    except Exception as e:
        return {
            "valid": False,
            "url": url,
            "error": str(e)
        }


def multi_fetch_consensus(url: str, n: int = 2, known_text: str | None = None) -> Dict:
    """Re-read the page and check the CONTENT still agrees with what we stored.

    Three things changed here, and each was producing a wrong answer on live
    data:

    * **It compared raw bytes.** Three sequential reads of an ASP.NET page never
      return identical bytes -- ViewState, a session token, a rendered
      timestamp, an ad rotation. Phase 2 measured `consensus_score: 0.33` on
      every live RBI fetch, meaning "two of my three reads disagreed", which was
      true and meaningless. It now compares normalised extracted TEXT, which is
      the thing the pipeline actually consumes and the thing a tamper would have
      to change.

    * **It threw away the fetch we already had.** `n=3` here plus the ingest
      fetch was four hits per source per run against servers that IP-ban. The
      snapshot's own text is now sample one (`known_text`), so the default
      costs ONE extra request instead of three.

    * **A failed re-read scored as disagreement.** `count / n` counted a timeout
      as a dissenting vote, so an unreachable server looked like a tampered one.
      The score is now over successful reads, with the failures reported
      separately.

    A disagreement here is still worth recording -- it is the only check that
    would notice a page rewritten between the fetch and the verification -- but
    see `AuthenticityAgent._should_escalate_to_hitl` for why it no longer, on
    its own, pins a source to `hitl_required` forever.
    """
    print(f"[INFO] Multi-fetch consensus ({n} sample(s)): {url}")

    texts: List[str] = []
    failures = 0

    if known_text is not None:
        texts.append(_consensus_text(known_text.encode("utf-8", "replace"), "text/plain"))

    for i in range(n):
        try:
            if i > 0 or known_text is not None:
                time.sleep(0.5)

            _response, body = fetch_bytes(url, check_challenge=False)
            texts.append(_consensus_text(body, _response.headers.get("Content-Type", "")))
            print(f"  Sample {i+1}: {len(texts[-1])} chars")

        except Exception as e:
            print(f"  Sample {i+1}: FAILED - {e}")
            failures += 1

    if not texts:
        return {
            "consensus_score": 0.0,
            "sources_checked": n,
            "successful_fetches": 0,
            "failed_fetches": failures,
            "hashes": [],
            "majority_hash": None,
            "all_match": False,
            "conclusive": False,   # nothing was compared; this is not evidence of tampering
        }

    hashes = [hashlib.sha256(t.encode("utf-8")).hexdigest() for t in texts]
    from collections import Counter
    majority_hash, count = Counter(hashes).most_common(1)[0]

    # Denominator is samples actually obtained. A timeout is missing evidence,
    # not a dissenting vote.
    consensus_score = count / len(hashes)

    print(f"[SUCCESS] Consensus score: {consensus_score} over {len(hashes)} sample(s)")

    return {
        "consensus_score": consensus_score,
        "sources_checked": n,
        "successful_fetches": len(hashes),
        "failed_fetches": failures,
        "hashes": hashes,
        "majority_hash": majority_hash,
        "all_match": len(set(hashes)) == 1,
        # One sample cannot disagree with itself. Saying so keeps the caller
        # from reading 1.0 as corroboration it never got.
        "conclusive": len(hashes) > 1,
    }


def _consensus_text(body: bytes, content_type: str) -> str:
    """What consensus compares: visible text, whitespace collapsed, casefolded.

    Deliberately the same extraction the pipeline stores (`extract_text_html`),
    so a mismatch here means the CONTENT changed -- not that a session cookie
    or a ViewState blob did.
    """
    from agents.agent_1_ingestion.tools import detect_encoding, extract_text_html

    text = body.decode(detect_encoding(body, content_type), errors="replace")
    if "html" in content_type.lower() or text.lstrip()[:200].lower().startswith(("<!doctype", "<html")):
        text = extract_text_html(text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def merkle_aggregate(data_hashes: List[str]) -> Dict:
    """Build Merkle tree"""
    if not data_hashes:
        return {"merkle_root": None, "leaves": 0}
    
    current_level = data_hashes.copy()
    
    while len(current_level) > 1:
        next_level = []
        
        for i in range(0, len(current_level), 2):
            left = current_level[i]
            right = current_level[i + 1] if i + 1 < len(current_level) else left
            
            combined = left + right
            parent_hash = hashlib.sha256(combined.encode()).hexdigest()
            next_level.append(parent_hash)
        
        current_level = next_level
    
    merkle_root = current_level[0]
    
    print(f"[SUCCESS] Merkle root: {merkle_root[:32]}...")
    
    return {
        "merkle_root": merkle_root,
        "leaves": len(data_hashes)
    }


def store_proof_ipfs(proof: dict) -> str:
    """Simulate IPFS storage"""
    proof_json = json.dumps(proof, sort_keys=True)
    proof_hash = hashlib.sha256(proof_json.encode()).hexdigest()
    
    cid = f"QmProof{proof_hash[:40]}"
    return cid


def timestamp_proof(content: str) -> Dict:
    """Generate timestamp proof"""
    timestamp = datetime.now(timezone.utc)
    
    return {
        "content_hash": hashlib.sha256(content.encode()).hexdigest(),
        "timestamp": timestamp.isoformat() + "Z",
        "timestamp_unix": int(timestamp.timestamp())
    }


def dns_verification(domain: str) -> Dict:
    """Verify DNS"""
    import socket
    
    try:
        ip_address = socket.gethostbyname(domain)
        return {
            "valid": True,
            "domain": domain,
            "ip_address": ip_address
        }
    except Exception as e:
        return {
            "valid": False,
            "domain": domain,
            "error": str(e)
        }


def domain_authenticity_check(domain: str) -> Dict:
    """Check domain authenticity"""
    KNOWN_LEGITIMATE = {
        'rbi.org.in', 'sebi.gov.in', 'sec.gov', 'mas.gov.sg',
        'fca.org.uk', 'federalregister.gov', 'dea.gov.in',
        'europa.eu', 'hkma.gov.hk', 'fsa.go.jp', 'fatf-gafi.org',
        'pfrda.org.in', 'cert-in.org.in',
    }

    # Every configured source is on a subdomain ("www.rbi.org.in"), so an exact
    # match never matched. The leading dot keeps "evilrbi.org.in" out.
    if any(domain == d or domain.endswith('.' + d) for d in KNOWN_LEGITIMATE):
        risk_score = 0.0
        flags = ["known_legitimate"]
    elif domain.endswith('.gov') or domain.endswith('.gov.in'):
        risk_score = 0.1
        flags = ["government_tld"]
    else:
        risk_score = 0.5
        flags = ["unknown_domain"]
    
    return {
        "domain": domain,
        "risk_score": risk_score,
        "is_legitimate": risk_score < 0.3,
        "flags": flags
    }


def compute_witness(url: str, content: bytes) -> str:
    """Generate witness data"""
    if isinstance(content, str):
        content = content.encode()
    
    content_hash = hashlib.sha256(content).hexdigest()
    witness_data = f"{url}:{content_hash}"
    witness_hash = hashlib.sha256(witness_data.encode()).hexdigest()
    
    return witness_hash
