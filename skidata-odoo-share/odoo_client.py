"""
Odoo XML-RPC client wrapper.

Key robustness behaviors:
  - Fast Batch Dedupe: checks existing ticket_sequences in bulk chunks (e.g. 1000/req)
    before processing, allowing 40,000 tickets to be evaluated in ~5 seconds.
  - Intra-batch dedupe: prevents duplicate creation if the input file contains identical tickets.
  - Per-row error isolation: one bad ticket's failure doesn't stop the rest of the batch.
  - Draft by default: process_batch only creates draft invoices unless
    post=True is passed. Registering a payment (pay=True) implies
    post=True, since Odoo requires an invoice to be posted before a
    payment can be registered against it.
  - Transient error retry with exponential backoff: handles 502/503/504
    HTML gateway timeout, proxy disconnects, and connection drops gracefully.
  - Micro-pacing between creates: protects Odoo web workers only when creating invoices.
"""

import http.client
import socket
import time
import xmlrpc.client

import config


def is_transient_rpc_error(exc: Exception) -> bool:
    """Detect transient gateway, proxy (502/503/504), network, or server overload errors."""
    msg = str(exc).lower()
    if "<!doctype html" in msg or "<html" in msg:
        return True
    if any(
        code in msg
        for code in (
            "502",
            "503",
            "504",
            "bad gateway",
            "gateway time-out",
            "service temporarily unavailable",
        )
    ):
        return True
    if any(
        net_err in msg
        for net_err in (
            "connection reset",
            "connection refused",
            "remotedisconnected",
            "timed out",
            "timeout",
            "broken pipe",
        )
    ):
        return True
    if isinstance(
        exc,
        (
            xmlrpc.client.ProtocolError,
            xmlrpc.client.ResponseError,
            ConnectionError,
            TimeoutError,
            socket.timeout,
            http.client.RemoteDisconnected,
            http.client.IncompleteRead,
            OSError,
        ),
    ):
        return True
    return False


class OdooClient:
    def __init__(self):
        try:
            socket.setdefaulttimeout(45)
        except Exception:
            pass
        self.url = config.ODOO_URL
        self.db = config.ODOO_DB
        common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common")
        for attempt in range(1, 4):
            try:
                self.uid = common.authenticate(
                    self.db, config.ODOO_USERNAME, config.ODOO_API_KEY, {}
                )
                break
            except Exception as exc:
                if attempt < 3 and is_transient_rpc_error(exc):
                    time.sleep(2 * attempt)
                    common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common")
                    continue
                raise
        if not self.uid:
            raise RuntimeError(
                "Odoo authentication failed -- check ODOO_USERNAME/ODOO_API_KEY"
            )
        self.models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object")

    def _execute(self, model, method, *args, max_retries=4, base_delay=2.0, **kwargs):
        """Execute an XML-RPC method on Odoo with exponential backoff for transient errors."""
        last_exc = None
        for attempt in range(max_retries):
            try:
                return self.models.execute_kw(
                    self.db,
                    self.uid,
                    config.ODOO_API_KEY,
                    model,
                    method,
                    list(args),
                    kwargs,
                )
            except Exception as exc:
                last_exc = exc
                if attempt < max_retries - 1 and is_transient_rpc_error(exc):
                    delay = base_delay * (2**attempt)
                    print(
                        f"Warning: Transient Odoo RPC error during {model}.{method} "
                        f"(attempt {attempt + 1}/{max_retries}): {exc!r}. Retrying in {delay:.1f}s..."
                    )
                    time.sleep(delay)
                    try:
                        self.models = xmlrpc.client.ServerProxy(
                            f"{self.url}/xmlrpc/2/object"
                        )
                    except Exception:
                        pass
                else:
                    raise last_exc

    def get_existing_ticket_sequences(
        self, ticket_sequences, chunk_size=1000, only_posted=True, require_paid=False
    ):
        """
        Batch dedupe check: returns a set of ticket_sequences that already exist in Odoo.
        By default, only checks for 'posted' invoices so interrupted/draft invoices are not falsely skipped.
        If require_paid=True, only considers invoices that are both posted and paid.
        Queries Odoo in chunks of chunk_size using 'in' operator to stay well within parameter limits.
        """
        existing = set()
        clean_sequences = [
            str(s).strip() for s in ticket_sequences if s and str(s).strip()
        ]
        unique_sequences = list(dict.fromkeys(clean_sequences))
        if not unique_sequences:
            return existing

        total_chunks = (len(unique_sequences) + chunk_size - 1) // chunk_size
        print(
            f"Batch checking {len(unique_sequences)} tickets against Odoo in {total_chunks} chunk(s)..."
        )

        domain_base = []
        if only_posted:
            domain_base.append(("state", "=", "posted"))
        if require_paid:
            domain_base.append(("payment_state", "in", ["paid", "in_payment"]))

        for idx in range(0, len(unique_sequences), chunk_size):
            chunk = unique_sequences[idx : idx + chunk_size]
            chunk_num = (idx // chunk_size) + 1
            domain = [("ticket_sequence", "in", chunk)] + domain_base
            try:
                records = self._execute(
                    "account.move",
                    "search_read",
                    domain,
                    ["ticket_sequence"],
                )
                for r in records:
                    seq = r.get("ticket_sequence")
                    if seq and isinstance(seq, str):
                        existing.add(seq.strip())
            except Exception as exc:
                print(
                    f"Error during batch dedupe check (chunk {chunk_num}/{total_chunks}): {exc!r}"
                )
                raise

        print(
            f"Batch dedupe check complete: found {len(existing)} existing tickets in Odoo."
        )
        return existing

    def get_existing_records_map(self, ticket_sequences, chunk_size=1000):
        """
        Batch query existing invoices in Odoo by ticket_sequence.
        Returns a dict: ticket_sequence -> {'id': move_id, 'state': state, 'payment_state': payment_state}
        In case of multiple records for the same ticket, prioritizes posted and paid records.
        """
        records_map = {}
        clean_sequences = [
            str(s).strip() for s in ticket_sequences if s and str(s).strip()
        ]
        unique_sequences = list(dict.fromkeys(clean_sequences))
        if not unique_sequences:
            return records_map

        total_chunks = (len(unique_sequences) + chunk_size - 1) // chunk_size
        fields = ["id", "ticket_sequence", "state", "payment_state"]

        for idx in range(0, len(unique_sequences), chunk_size):
            chunk = unique_sequences[idx : idx + chunk_size]
            chunk_num = (idx // chunk_size) + 1
            domain = [("ticket_sequence", "in", chunk)]
            try:
                records = self._execute(
                    "account.move",
                    "search_read",
                    domain,
                    fields,
                )
                for r in records:
                    seq = str(r.get("ticket_sequence") or "").strip()
                    if not seq:
                        continue
                    existing_entry = records_map.get(seq)
                    if not existing_entry:
                        records_map[seq] = r
                    else:
                        # Prioritize posted over draft/cancelled
                        if r.get("state") == "posted" and existing_entry.get("state") != "posted":
                            records_map[seq] = r
                        # Prioritize paid over not_paid
                        elif r.get("payment_state") in ("paid", "in_payment") and existing_entry.get("payment_state") not in ("paid", "in_payment"):
                            records_map[seq] = r
            except Exception as exc:
                print(
                    f"Error during batch records query (chunk {chunk_num}/{total_chunks}): {exc!r}"
                )
                raise

        return records_map

    def already_posted(self, ticket_sequence):
        """Dedupe check: does an account.move with this ticket_sequence exist already in posted state?"""
        ids = self._execute(
            "account.move",
            "search",
            [("ticket_sequence", "=", ticket_sequence), ("state", "=", "posted")],
            limit=1,
        )
        return bool(ids)

    def create_invoice(self, payload):
        """Create a single draft invoice. Returns the new move id."""
        return self._execute("account.move", "create", payload)

    def create_invoices_batch(self, payloads_list):
        """
        Attempt to create a batch of draft invoices in a single RPC call.
        Returns a list of move_ids.
        """
        if not payloads_list:
            return []
        res = self._execute("account.move", "create", payloads_list)
        if isinstance(res, int):
            return [res]
        if isinstance(res, (list, tuple)):
            return list(res)
        raise ValueError(f"Unexpected return type from batch create: {type(res)}")

    def action_post(self, move_id):
        """Validate (post) a draft invoice."""
        return self._execute("account.move", "action_post", [move_id])

    def action_post_batch(self, move_ids):
        """
        Validate (post) multiple draft invoices in a single RPC call.
        """
        if not move_ids:
            return True
        return self._execute("account.move", "action_post", list(move_ids))

    def register_payment(self, move_id, journal_id=None):
        """
        Register a full payment against a posted invoice via the standard
        account.payment.register wizard.
        """
        ctx = {"active_model": "account.move", "active_ids": [move_id]}
        vals = {"journal_id": journal_id} if journal_id else {}
        wizard_id = self._execute(
            "account.payment.register", "create", vals, context=ctx
        )
        return self._execute(
            "account.payment.register", "action_create_payments", [wizard_id], context=ctx
        )

    def register_payments_batch(self, move_ids, journal_id=None):
        """
        Register a full payment against multiple posted invoices
        in a single wizard call.
        """
        if not move_ids:
            return True
        ctx = {"active_model": "account.move", "active_ids": list(move_ids)}
        vals = {"journal_id": journal_id} if journal_id else {}
        wizard_id = self._execute(
            "account.payment.register", "create", vals, context=ctx
        )
        return self._execute(
            "account.payment.register", "action_create_payments", [wizard_id], context=ctx
        )

    def process_batch(
        self,
        ticket_payloads,
        post=False,
        pay=False,
        payment_journal_id=None,
        pacing_delay=0.08,
        existing_sequences_set=None,
        batch_size=50,
    ):
        """
        ticket_payloads: list of (access_id_or_ticket_sequence, payload) tuples.
        post: validate (action_post) each created invoice.
        pay: register a full payment for each invoice (implies post=True).
        pacing_delay: sleep in seconds between batches to protect Odoo web workers (default: 80ms).
        existing_sequences_set: optional set of ticket_sequences known to exist already in Odoo.
                                If None, auto-fetches using get_existing_ticket_sequences().
        batch_size: number of draft invoices created per RPC call (default: 50).
        """
        if pay:
            post = True

        batch_size = max(1, batch_size or 50)
        results = {"created": [], "skipped_duplicate": [], "failed": []}

        # 1. Fast Batch Query for all ticket sequences if not provided
        existing_records_map = {}
        if existing_sequences_set is None:
            all_seqs = [
                payload.get("ticket_sequence")
                for _, payload in ticket_payloads
                if isinstance(payload, dict) and payload.get("ticket_sequence")
            ]
            existing_records_map = self.get_existing_records_map(all_seqs)
            existing_sequences_set = set(existing_records_map.keys())
        else:
            existing_sequences_set = set(existing_sequences_set)

        # 2. Separate into existing records (skip or auto-heal) vs brand new tickets
        seen_in_this_run = set(existing_sequences_set)
        brand_new_payloads = []
        for key, payload in ticket_payloads:
            ticket_sequence = str(payload.get("ticket_sequence") or "").strip()
            if not ticket_sequence:
                results["failed"].append(
                    {"ticket_sequence": "", "error": "Missing ticket_sequence in payload"}
                )
                continue

            # Deduplication & Auto-Heal for Existing / Intra-File Records
            if ticket_sequence in seen_in_this_run:
                rec = existing_records_map.get(ticket_sequence)
                if rec:
                    move_id = rec.get("id")
                    move_state = rec.get("state")
                    pay_state = rec.get("payment_state")

                    # Case A: Invoice is posted but payment dropped/missing -> Auto-heal payment!
                    if pay and move_state == "posted" and pay_state not in ("paid", "in_payment"):
                        try:
                            self.register_payment(move_id, journal_id=payment_journal_id)
                            entry = {
                                "ticket_sequence": ticket_sequence,
                                "move_id": move_id,
                                "posted": True,
                                "paid": True,
                                "healed": True,
                            }
                            results["created"].append(entry)
                            rec["payment_state"] = "paid"
                            continue
                        except Exception as pay_exc:
                            results["failed"].append(
                                {
                                    "ticket_sequence": ticket_sequence,
                                    "error": f"Failed to register payment on existing posted move {move_id}: {pay_exc}",
                                }
                            )
                            continue

                    # Case B: Invoice exists in draft -> Auto-heal post and pay!
                    elif move_state == "draft":
                        try:
                            if post:
                                self.action_post(move_id)
                                rec["state"] = "posted"
                            if pay:
                                self.register_payment(move_id, journal_id=payment_journal_id)
                                rec["payment_state"] = "paid"
                            entry = {
                                "ticket_sequence": ticket_sequence,
                                "move_id": move_id,
                                "posted": (rec.get("state") == "posted"),
                                "paid": (rec.get("payment_state") in ("paid", "in_payment")),
                                "healed": True,
                            }
                            results["created"].append(entry)
                            continue
                        except Exception as draft_exc:
                            results["failed"].append(
                                {
                                    "ticket_sequence": ticket_sequence,
                                    "error": f"Failed to post/pay draft move {move_id}: {draft_exc}",
                                }
                            )
                            continue

                # Case C: Fully posted & paid OR intra-file duplicate -> Skip duplicate cleanly
                results["skipped_duplicate"].append(ticket_sequence)
                continue

            # Brand new ticket to ingest
            seen_in_this_run.add(ticket_sequence)
            brand_new_payloads.append((ticket_sequence, payload))

        if not brand_new_payloads:
            return results

        # 3. Process brand new tickets in batches with automatic 1-by-1 fallback
        total_brand_new = len(brand_new_payloads)
        total_batches = (total_brand_new + batch_size - 1) // batch_size
        print(
            f"Ingesting {total_brand_new} brand new tickets in {total_batches} batch(es) "
            f"(batch_size={batch_size})..."
        )

        for b_idx in range(0, total_brand_new, batch_size):
            chunk = brand_new_payloads[b_idx : b_idx + batch_size]
            batch_num = (b_idx // batch_size) + 1
            chunk_payloads = [p for _, p in chunk]

            batch_created = False
            move_ids = []

            # FAST PATH: Try batch creation of the draft invoices
            try:
                move_ids = self.create_invoices_batch(chunk_payloads)
                if len(move_ids) == len(chunk):
                    batch_created = True
                else:
                    print(
                        f"Warning: Batch {batch_num} returned {len(move_ids)} IDs for {len(chunk)} payloads. "
                        "Falling back to 1-by-1 per-row isolation..."
                    )
            except Exception as batch_exc:
                print(
                    f"Warning: Batch {batch_num} create failed: {batch_exc!r}. "
                    "Falling back to 1-by-1 per-row isolation..."
                )

            if batch_created:
                # Batch post
                post_errors = {}
                posted_flags = [False] * len(move_ids)
                if post:
                    try:
                        self.action_post_batch(move_ids)
                        posted_flags = [True] * len(move_ids)
                    except Exception as post_exc:
                        print(
                            f"Warning: Batch {batch_num} post failed: {post_exc!r}. "
                            "Falling back to individual post..."
                        )
                        for idx, m_id in enumerate(move_ids):
                            try:
                                self.action_post(m_id)
                                posted_flags[idx] = True
                            except Exception as single_post_exc:
                                post_errors[m_id] = str(single_post_exc)
                                chunk_seq = chunk[idx][0]
                                print(
                                    f"Warning: Individual post failed for ticket {chunk_seq} "
                                    f"(move {m_id}): {single_post_exc}"
                                )

                # Payments: fast batch payment first, with automatic 1-by-1 fallback
                batch_entries = []
                for (seq, _), m_id, was_posted in zip(chunk, move_ids, posted_flags):
                    entry = {
                        "ticket_sequence": seq,
                        "move_id": m_id,
                        "posted": was_posted,
                        "paid": False,
                    }
                    if not was_posted and m_id in post_errors:
                        entry["post_error"] = post_errors[m_id]
                    batch_entries.append(entry)

                if pay:
                    posted_moves = [e["move_id"] for e in batch_entries if e["posted"]]
                    batch_pay_ok = False
                    if posted_moves:
                        try:
                            self.register_payments_batch(posted_moves, journal_id=payment_journal_id)
                            batch_pay_ok = True
                            for e in batch_entries:
                                if e["posted"]:
                                    e["paid"] = True
                        except Exception as batch_pay_err:
                            print(
                                f"Warning: Batch {batch_num} payment failed: {batch_pay_err!r}. "
                                "Falling back to individual payments..."
                            )

                    if not batch_pay_ok:
                        for e in batch_entries:
                            if e["posted"] and not e["paid"]:
                                try:
                                    self.register_payment(e["move_id"], journal_id=payment_journal_id)
                                    e["paid"] = True
                                except Exception as pay_err:
                                    e["pay_error"] = str(pay_err)

                for e in batch_entries:
                    existing_sequences_set.add(e["ticket_sequence"])
                    results["created"].append(e)

                print(
                    f"  [Progress] Batch {batch_num}/{total_batches}: Ingested {len(chunk)} tickets "
                    f"(Total created: {len(results['created'])}/{total_brand_new})"
                )
                if pacing_delay and pacing_delay > 0:
                    time.sleep(pacing_delay)

            else:
                # SAFE 1-BY-1 FALLBACK WITH ZERO DATA LOSS AND PER-ROW ISOLATION
                for seq, payload in chunk:
                    try:
                        # Check if draft was already created in Odoo before failure
                        draft_ids = self._execute(
                            "account.move",
                            "search",
                            [("ticket_sequence", "=", seq)],
                            limit=1,
                        )
                        if draft_ids:
                            m_id = draft_ids[0]
                        else:
                            m_id = self.create_invoice(payload)

                        entry = {
                            "ticket_sequence": seq,
                            "move_id": m_id,
                            "posted": False,
                            "paid": False,
                        }
                        if post:
                            try:
                                self.action_post(m_id)
                                entry["posted"] = True
                            except Exception as p_err:
                                if "already posted" in str(p_err).lower():
                                    entry["posted"] = True
                                else:
                                    entry["post_error"] = str(p_err)

                        if pay and entry["posted"]:
                            try:
                                self.register_payment(m_id, journal_id=payment_journal_id)
                                entry["paid"] = True
                            except Exception as pay_err:
                                if "already paid" in str(pay_err).lower():
                                    entry["paid"] = True
                                else:
                                    entry["pay_error"] = str(pay_err)

                        existing_sequences_set.add(seq)
                        results["created"].append(entry)
                        if pacing_delay and pacing_delay > 0:
                            time.sleep(pacing_delay)
                    except Exception as row_err:
                        results["failed"].append({"ticket_sequence": seq, "error": str(row_err)})

        return results
