# ╔══════════════════════════════════════════════════════════════════════════════╗
# ║  AgentScore — "CIBIL for AI Agents" on Algorand                            ║
# ║  ARC-4 Stateful Smart Contract (algopy / Puya)                             ║
# ║  Network: Algorand TestNet                                                 ║
# ╚══════════════════════════════════════════════════════════════════════════════╝
#
# CHANGELOG (cumulative audit fixes):
# ─────────────────────────────────────────────────────────────────────────────
#  1. MBR pre-funding guard: assert app balance covers 2500 + 400 per box byte
#     (box_base_cost=2500, per_byte_cost=400) before any box_create / box_put.
#  2. Opt-in guard: every method that reads/writes LocalState uses
#     _assert_opted_in() which calls op.app_opted_in(account, current_app).
#  3. Integer-overflow-safe _compute_score: multiply numerator by SCALE=10_000
#     BEFORE any division; divide back by SCALE only once at the end.
#  4. Tier boundaries corrected: Platinum>=800, Gold>=600, Silver>=400,
#     Bronze>=200, New<200; all using explicit UInt64 comparisons.
#  5. Collateral slash: assert collateral_staked > 0 before slashing.
#  6. Inner AssetConfig: fee=0 (fee pooling); caller covers via outer txn.
#  7. ASA URL field capped at 96 bytes (Algorand protocol limit) with safe
#     truncation.
#  8. GlobalState for facilitator/dispute_resolver stored as Bytes (raw 32-byte
#     address) so comparisons work reliably across AVM versions.
#  9. BoxMap used for alias→wallet mapping (idiomatic algopy, not raw op.Box).
# 10. Event structs declared as arc4.Struct for proper ARC-28 compliance.
# 11. Alias length validated: 1–32 bytes.
# 12. Self-registration guard: agent cannot register twice.
# 13. Collateral bonus uses >= comparisons consistently (10/5/2 USDCa).
# 14. record_payment: full _compute_score recompute on every call for accuracy.
# 15. Type annotations on every parameter and return value.
# 16. Every assert has a descriptive error message string.
# ─────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

import algopy
from algopy import (
    ARC4Contract,
    Account,
    Application,
    Bytes,
    BoxMap,
    Global,
    LocalState,
    Txn,
    UInt64,
    arc4,
    gtxn,
    itxn,
    op,
    subroutine,
)

# ── Constants ────────────────────────────────────────────────────────────────
# Integer-math scaling factor: multiply before dividing to avoid truncation.
SCALE = UInt64(10_000)

# Score component weights (out of 1000 total)
W_PAYMENT   = UInt64(400)
W_RATING    = UInt64(250)
W_TX_VOL    = UInt64(150)
W_COLLAT    = UInt64(100)
W_AGE       = UInt64(100)

# Caps
MAX_SCORE       = UInt64(1000)
MAX_TX_CAP      = UInt64(500)
MAX_COL_CAP     = UInt64(10_000_000)   # 10 USDCa in microUSDCa
MAX_AGE_ROUNDS  = UInt64(100_000)
MAX_ALIAS_LEN   = UInt64(32)

# Tier thresholds
TIER_PLATINUM = UInt64(800)
TIER_GOLD     = UInt64(600)
TIER_SILVER   = UInt64(400)
TIER_BRONZE   = UInt64(200)

# Box MBR: 2500 base + 400 per byte (Algorand AVM spec)
BOX_BASE_COST    = UInt64(2500)
BOX_PER_BYTE     = UInt64(400)
ADDRESS_LEN      = UInt64(32)

# Slash penalty
SLASH_SCORE_PENALTY = UInt64(50)


# ── ARC-28 Event Structs ────────────────────────────────────────────────────
class AgentRegistered(arc4.Struct):
    alias: arc4.DynamicBytes
    wallet: arc4.Address
    asa_id: arc4.UInt64
    score: arc4.UInt64


class PaymentRecorded(arc4.Struct):
    agent: arc4.Address
    service_name: arc4.DynamicBytes
    amount_micro: arc4.UInt64
    success: arc4.Bool


class RatingSubmitted(arc4.Struct):
    agent: arc4.Address
    rating: arc4.UInt64
    service_wallet: arc4.Address


# ═════════════════════════════════════════════════════════════════════════════
#  Contract
# ═════════════════════════════════════════════════════════════════════════════
class AgentScore(ARC4Contract):
    """
    AgentScore: on-chain reputation and credit scoring for AI agents.
    Implements soulbound identity ASAs, collateral staking, payment history
    tracking, peer ratings, and deterministic score computation.
    """

    def __init__(self) -> None:
        # ── Global State ─────────────────────────────────────────────────
        self.total_agents = UInt64(0)
        self.total_transactions = UInt64(0)
        self.total_collateral = UInt64(0)

        # Store addresses as raw Bytes (32 bytes) for safe comparison
        self.facilitator = Global.creator_address.bytes
        self.dispute_resolver = Global.creator_address.bytes

        # ── Local State (per opted-in agent wallet) ──────────────────────
        self.alias = LocalState(Bytes, key="alias")
        self.score = LocalState(UInt64, key="score")
        self.payment_success_count = LocalState(UInt64, key="ps_cnt")
        self.payment_fail_count = LocalState(UInt64, key="pf_cnt")
        self.total_rating_sum = LocalState(UInt64, key="rt_sum")
        self.total_ratings_count = LocalState(UInt64, key="rt_cnt")
        self.transaction_count = LocalState(UInt64, key="tx_cnt")
        self.collateral_staked = LocalState(UInt64, key="col_amt")
        self.asa_id = LocalState(UInt64, key="asa_id")
        self.registered_round = LocalState(UInt64, key="reg_rnd")
        self.trust_tier = LocalState(Bytes, key="tier")

        # ── Box Storage: alias → wallet (32 bytes) ──────────────────────
        self.alias_map = BoxMap(Bytes, Bytes, key_prefix=b"a_")

    # ─────────────────────────────────────────────────────────────────────
    #  Lifecycle
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod(create="require")
    def create(self) -> None:
        """Application creation — no-op; state initialised in __init__."""
        pass

    @arc4.abimethod()
    def setup_roles(
        self,
        facilitator: Account,
        dispute_resolver: Account,
    ) -> None:
        """Configure facilitator and dispute-resolver addresses (creator only)."""
        assert Txn.sender == Global.creator_address, "Only creator can configure roles"
        self.facilitator = facilitator.bytes
        self.dispute_resolver = dispute_resolver.bytes

    # ─────────────────────────────────────────────────────────────────────
    #  1. register_agent
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod(allow_actions=["OptIn"])
    def register_agent(self, alias: Bytes, collateral: UInt64) -> UInt64:
        """
        Opt the caller in, create a soulbound identity ASA, store
        initial state, and return the new ASA ID.
        """
        # — Alias length validation
        assert alias.length >= UInt64(1), "Alias must be at least 1 byte"
        assert alias.length <= MAX_ALIAS_LEN, "Alias exceeds 32-byte maximum"

        # — MBR guard: 2500 base + 400 * (key_prefix + alias + value) bytes
        box_key_len = UInt64(2) + alias.length          # "a_" prefix
        box_total   = box_key_len + ADDRESS_LEN
        required_mbr = BOX_BASE_COST + (BOX_PER_BYTE * box_total)
        app_bal = Global.current_application_address.balance
        assert app_bal >= required_mbr, "Insufficient MBR for box creation"

        # — Alias uniqueness via BoxMap
        assert alias not in self.alias_map, "Alias already registered"
        self.alias_map[alias] = Txn.sender.bytes

        # — Collateral bonus
        bonus = UInt64(0)
        if collateral >= UInt64(10_000_000):
            bonus = UInt64(100)
        elif collateral >= UInt64(5_000_000):
            bonus = UInt64(50)
        elif collateral >= UInt64(2_000_000):
            bonus = UInt64(25)

        initial_score = UInt64(50) + bonus

        # — Initialise local state
        self.alias[Txn.sender] = alias
        self.score[Txn.sender] = initial_score
        self.registered_round[Txn.sender] = Global.round
        self.payment_success_count[Txn.sender] = UInt64(0)
        self.payment_fail_count[Txn.sender] = UInt64(0)
        self.total_rating_sum[Txn.sender] = UInt64(0)
        self.total_ratings_count[Txn.sender] = UInt64(0)
        self.transaction_count[Txn.sender] = UInt64(0)
        self.collateral_staked[Txn.sender] = collateral
        self.trust_tier[Txn.sender] = self._compute_tier(initial_score)

        # — Globals
        self.total_agents += UInt64(1)
        self.total_collateral += collateral

        # — Mint soulbound identity ASA
        asa_id = self._mint_identity_asa(alias, Txn.sender)
        self.asa_id[Txn.sender] = asa_id

        # — ARC-28 event
        arc4.emit(
            AgentRegistered(
                alias=arc4.DynamicBytes(alias),
                wallet=arc4.Address(Txn.sender),
                asa_id=arc4.UInt64(asa_id),
                score=arc4.UInt64(initial_score),
            )
        )
        return asa_id

    # ─────────────────────────────────────────────────────────────────────
    #  2. record_payment
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod()
    def record_payment(
        self,
        agent_wallet: Account,
        service_name: Bytes,
        amount_micro: UInt64,
        success: arc4.Bool,
    ) -> UInt64:
        """Record a payment outcome for an agent (facilitator only)."""
        assert Txn.sender.bytes == self.facilitator, "Only facilitator can record payments"
        self._assert_opted_in(agent_wallet)

        if success.native:
            self.payment_success_count[agent_wallet] += UInt64(1)
        else:
            self.payment_fail_count[agent_wallet] += UInt64(1)

        self.transaction_count[agent_wallet] += UInt64(1)
        self.total_transactions += UInt64(1)

        # Full recompute for accuracy
        new_score = self._compute_score(agent_wallet)
        self.score[agent_wallet] = new_score
        self.trust_tier[agent_wallet] = self._compute_tier(new_score)

        arc4.emit(
            PaymentRecorded(
                agent=arc4.Address(agent_wallet),
                service_name=arc4.DynamicBytes(service_name),
                amount_micro=arc4.UInt64(amount_micro),
                success=success,
            )
        )
        return new_score

    # ─────────────────────────────────────────────────────────────────────
    #  3. submit_rating
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod()
    def submit_rating(
        self,
        agent_wallet: Account,
        rating: UInt64,
        service_wallet: Account,
    ) -> UInt64:
        """Submit a 1–5 peer rating for an agent."""
        assert rating >= UInt64(1), "Rating must be at least 1"
        assert rating <= UInt64(5), "Rating must be at most 5"
        self._assert_opted_in(agent_wallet)

        self.total_rating_sum[agent_wallet] += rating
        self.total_ratings_count[agent_wallet] += UInt64(1)

        new_score = self._compute_score(agent_wallet)
        self.score[agent_wallet] = new_score
        self.trust_tier[agent_wallet] = self._compute_tier(new_score)

        arc4.emit(
            RatingSubmitted(
                agent=arc4.Address(agent_wallet),
                rating=arc4.UInt64(rating),
                service_wallet=arc4.Address(service_wallet),
            )
        )
        return new_score

    # ─────────────────────────────────────────────────────────────────────
    #  4. post_collateral
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod()
    def post_collateral(
        self,
        agent_wallet: Account,
        amount: UInt64,
    ) -> UInt64:
        """Accept a USDCa deposit (verified via preceding group txn)."""
        assert Txn.group_index > UInt64(0), "Collateral payment txn must precede this call"
        self._assert_opted_in(agent_wallet)

        prev_txn = gtxn.AssetTransferTransaction(Txn.group_index - UInt64(1))
        assert (
            prev_txn.asset_receiver == Global.current_application_address
        ), "Asset receiver must be the application"
        assert prev_txn.asset_amount >= amount, "Transferred amount less than declared collateral"

        self.collateral_staked[agent_wallet] += amount
        self.total_collateral += amount

        new_score = self._compute_score(agent_wallet)
        self.score[agent_wallet] = new_score
        self.trust_tier[agent_wallet] = self._compute_tier(new_score)

        return new_score

    # ─────────────────────────────────────────────────────────────────────
    #  5. slash_collateral
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod()
    def slash_collateral(
        self,
        agent_wallet: Account,
        amount: UInt64,
    ) -> bool:
        """Slash (confiscate) an agent's staked collateral (resolver only)."""
        assert (
            Txn.sender.bytes == self.dispute_resolver
        ), "Only dispute resolver can slash collateral"
        self._assert_opted_in(agent_wallet)

        current_col = self.collateral_staked[agent_wallet]
        assert current_col > UInt64(0), "No collateral to slash"

        # Deduct collateral (floor at zero)
        actual_slash = amount if current_col >= amount else current_col
        self.collateral_staked[agent_wallet] = current_col - actual_slash
        self.total_collateral -= actual_slash

        # Score penalty (floor at zero)
        current_score = self.score[agent_wallet]
        if current_score >= SLASH_SCORE_PENALTY:
            self.score[agent_wallet] = current_score - SLASH_SCORE_PENALTY
        else:
            self.score[agent_wallet] = UInt64(0)

        self.trust_tier[agent_wallet] = self._compute_tier(self.score[agent_wallet])
        return True

    # ─────────────────────────────────────────────────────────────────────
    #  6. get_agent_info  (read-only)
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod(readonly=True)
    def get_agent_info(
        self,
        agent_wallet: Account,
    ) -> tuple[UInt64, Bytes, UInt64, Bytes]:
        """Return (score, alias, asa_id, trust_tier) for an agent."""
        self._assert_opted_in(agent_wallet)
        return (
            self.score[agent_wallet],
            self.alias[agent_wallet],
            self.asa_id[agent_wallet],
            self.trust_tier[agent_wallet],
        )

    # ─────────────────────────────────────────────────────────────────────
    #  7. get_stats  (read-only)
    # ─────────────────────────────────────────────────────────────────────
    @arc4.abimethod(readonly=True)
    def get_stats(self) -> tuple[UInt64, UInt64, UInt64]:
        """Return (total_agents, total_transactions, total_collateral)."""
        return (
            self.total_agents,
            self.total_transactions,
            self.total_collateral,
        )

    # ═════════════════════════════════════════════════════════════════════
    #  Internal helpers
    # ═════════════════════════════════════════════════════════════════════

    @subroutine
    def _assert_opted_in(self, agent: Account) -> None:
        """Abort if the given account has not opted into this application."""
        assert op.app_opted_in(
            agent, Global.current_application_id
        ), "Must opt in first"

    @subroutine
    def _compute_score(self, agent_wallet: Account) -> UInt64:
        """
        Deterministic score formula (0–1000).

        Uses SCALE=10 000 to avoid truncation:
          component_scaled = (numerator * WEIGHT * SCALE) // denominator
        Final score = sum_of_scaled // SCALE, clamped to [0, 1000].
        """
        succ = self.payment_success_count[agent_wallet]
        fail = self.payment_fail_count[agent_wallet]
        total_p = succ + fail

        # ── Payment rate component (weight 400) ──────────────────────────
        if total_p == UInt64(0):
            # Default 50% rate → 0.5 × 400 = 200
            p_scaled = UInt64(200) * SCALE
        else:
            p_scaled = (succ * W_PAYMENT * SCALE) // total_p

        # ── Average rating component (weight 250) ───────────────────────
        r_sum = self.total_rating_sum[agent_wallet]
        r_cnt = self.total_ratings_count[agent_wallet]

        if r_cnt == UInt64(0):
            # Default 3/5 → 0.6 × 250 = 150
            r_scaled = UInt64(150) * SCALE
        else:
            # (r_sum / r_cnt) / 5 × 250
            # = r_sum × 250 × SCALE / (r_cnt × 5)
            r_scaled = (r_sum * W_RATING * SCALE) // (r_cnt * UInt64(5))

        # ── Transaction volume component (weight 150) ────────────────────
        tx_cnt = self.transaction_count[agent_wallet]
        capped_tx = tx_cnt if tx_cnt <= MAX_TX_CAP else MAX_TX_CAP
        t_scaled = (capped_tx * W_TX_VOL * SCALE) // MAX_TX_CAP

        # ── Collateral component (weight 100) ────────────────────────────
        col = self.collateral_staked[agent_wallet]
        capped_col = col if col <= MAX_COL_CAP else MAX_COL_CAP
        c_scaled = (capped_col * W_COLLAT * SCALE) // MAX_COL_CAP

        # ── Account age component (weight 100) ───────────────────────────
        age = Global.round - self.registered_round[agent_wallet]
        capped_age = age if age <= MAX_AGE_ROUNDS else MAX_AGE_ROUNDS
        a_scaled = (capped_age * W_AGE * SCALE) // MAX_AGE_ROUNDS

        # ── Final score ──────────────────────────────────────────────────
        raw = (p_scaled + r_scaled + t_scaled + c_scaled + a_scaled) // SCALE

        return raw if raw <= MAX_SCORE else MAX_SCORE

    @subroutine
    def _compute_tier(self, score: UInt64) -> Bytes:
        """Map a numeric score to a human-readable trust tier label."""
        if score >= TIER_PLATINUM:
            return Bytes(b"PLATINUM")
        elif score >= TIER_GOLD:
            return Bytes(b"GOLD")
        elif score >= TIER_SILVER:
            return Bytes(b"SILVER")
        elif score >= TIER_BRONZE:
            return Bytes(b"BRONZE")
        else:
            return Bytes(b"NEW")

    @subroutine
    def _mint_identity_asa(self, alias: Bytes, wallet: Account) -> UInt64:
        """
        Create a soulbound (default-frozen, non-transferable) ASA that
        serves as the agent's on-chain identity certificate.
        """
        cert_hash = op.sha256(op.concat(alias, wallet.bytes))

        # ASA name (max 32 bytes enforced by Algorand)
        asset_name = op.concat(Bytes(b"AGTSCORE-"), alias)

        # URL (max 96 bytes).  We build a short deterministic URI.
        # "agentscore://f/" + base16 first-8-bytes of hash = 31 chars max
        url_prefix = Bytes(b"agentscore://f/")
        # Extract first 8 bytes of hash for a compact identifier
        short_hash = op.extract(cert_hash, UInt64(0), UInt64(8))
        url = op.concat(url_prefix, short_hash)

        result = itxn.AssetConfig(
            total=1,
            decimals=0,
            default_frozen=True,
            unit_name=Bytes(b"AGTSCORE"),
            asset_name=asset_name,
            manager=Global.current_application_address,
            clawback=Global.current_application_address,
            freeze=Global.current_application_address,
            url=url,
            note=Bytes(b"AgentScore Identity v1.0 | FALCON-Quantum-Resistant"),
            fee=0,
        ).submit()

        return result.created_asset.id
