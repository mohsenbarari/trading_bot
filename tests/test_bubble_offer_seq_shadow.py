"""Unit tests for the isolated Direct Offer-Sequence Neural Shadow model.

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests/test_bubble_offer_seq_shadow.py -v
"""

from __future__ import annotations

from dataclasses import replace
import json
import math
from pathlib import Path
import tempfile
import unittest

import numpy as np
import torch

from core.market_intelligence import bubble_offer_seq_shadow as offer_seq
from tests.test_bubble_pattern_lab import shared_fixture


class OfferSeqWindowCausalityTests(unittest.TestCase):
    """The raw-offer window extractor must never see the future."""

    def test_offer_window_extractor_strictly_causal(self) -> None:
        fixture = shared_fixture()
        tape = fixture["tape"]
        dataset = fixture["dataset"]
        bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
        bubbles = np.asarray(dataset.bubble_bps, dtype=np.float64)
        seq_len = 48

        base = offer_seq.extract_causal_offer_windows(
            tape, bar_epochs, bubbles, seq_len=seq_len
        )
        self.assertEqual(base["cont"].shape, (bar_epochs.size, seq_len, 18))
        self.assertEqual(base["cont"].dtype, np.float32)
        self.assertEqual(base["submarket_ids"].dtype, np.int64)
        self.assertEqual(base["event_ids"].dtype, np.int64)
        self.assertEqual(base["valid_mask"].dtype, bool)
        self.assertTrue(bool(base["valid_mask"].any()))

        probe_row = int(bar_epochs.size // 2)
        t_probe = int(bar_epochs[probe_row])
        future = np.asarray(tape.effective_known_epoch, dtype=np.float64) > float(
            t_probe
        )
        self.assertGreater(int(np.count_nonzero(future)), 0)

        mutated = replace(
            tape,
            clean_price_toman=np.where(
                future,
                np.asarray(tape.clean_price_toman, dtype=np.float64) * 1.75 + 13_000.0,
                np.asarray(tape.clean_price_toman, dtype=np.float64),
            ),
            quantity=np.where(
                future,
                np.asarray(tape.quantity, dtype=np.float64) * 11.0 + 3.0,
                np.asarray(tape.quantity, dtype=np.float64),
            ),
            side_sign=np.where(
                future,
                -np.asarray(tape.side_sign, dtype=np.int64),
                np.asarray(tape.side_sign, dtype=np.int64),
            ),
            event_code=np.where(
                future,
                (np.asarray(tape.event_code, dtype=np.int64) + 7) % 32,
                np.asarray(tape.event_code, dtype=np.int64),
            ),
            event_flags=np.where(
                future,
                np.asarray(tape.event_flags, dtype=np.int64) ^ 0x00AA,
                np.asarray(tape.event_flags, dtype=np.int64),
            ),
            submarket_code=np.where(
                future,
                (np.asarray(tape.submarket_code, dtype=np.int64) + 3) % 7,
                np.asarray(tape.submarket_code, dtype=np.int64),
            ),
            offer_bubble_bps=np.where(
                future,
                np.asarray(tape.offer_bubble_bps, dtype=np.float64) + 123.0,
                np.asarray(tape.offer_bubble_bps, dtype=np.float64),
            ),
            parity_toman=np.where(
                future,
                np.asarray(tape.parity_toman, dtype=np.float64) * 1.02,
                np.asarray(tape.parity_toman, dtype=np.float64),
            ),
        )
        self.assertNotEqual(
            float(np.nansum(np.asarray(mutated.clean_price_toman, np.float64))),
            float(np.nansum(np.asarray(tape.clean_price_toman, np.float64))),
        )

        after = offer_seq.extract_causal_offer_windows(
            mutated, bar_epochs, bubbles, seq_len=seq_len
        )
        causal_rows = np.flatnonzero(bar_epochs <= t_probe)
        self.assertGreater(int(causal_rows.size), 0)
        for key in ("cont", "submarket_ids", "event_ids", "valid_mask"):
            np.testing.assert_array_equal(
                base[key][causal_rows],
                after[key][causal_rows],
                err_msg=f"future offers leaked into {key}",
            )
            np.testing.assert_array_equal(base[key][probe_row], after[key][probe_row])


class OfferSeqNetForwardTests(unittest.TestCase):
    """Forward pass shape, pad safety and padding invariance."""

    def test_offer_seq_net_forward_and_all_padded_safe(self) -> None:
        torch.manual_seed(0)
        batch, length, horizons = 4, 16, 3
        net = offer_seq.OfferSequenceAttentionNet(
            num_horizons=horizons,
            context_dim=5,
            d_model=32,
            nhead=4,
            num_layers=2,
            dropout=0.1,
        )
        net.eval()
        with torch.no_grad():
            cont = torch.randn(batch, length, offer_seq.N_OFFER_CONT_CHANNELS)
            sub = torch.randint(0, offer_seq.PAD_SUBMARKET_ID + 1, (batch, length))
            evt = torch.randint(1, offer_seq.PAD_EVENT_ID + 1, (batch, length))
            valid = torch.zeros(batch, length, dtype=torch.bool)
            valid[:, length // 2 :] = True
            context = torch.randn(batch, 5)
            overnight = torch.zeros(batch, horizons)
            overnight[:, -1] = 1.0

            out = net(cont, sub, evt, valid, context=context, overnight_flags=overnight)
            self.assertEqual(tuple(out.shape), (batch, horizons))
            self.assertTrue(bool(torch.isfinite(out).all()))

            intraday_only = net(cont, sub, evt, valid, context=context)
            self.assertEqual(tuple(intraday_only.shape), (batch, horizons))
            self.assertTrue(bool(torch.isfinite(intraday_only).all()))

            all_padded = torch.zeros(batch, length, dtype=torch.bool)
            out_padded = net(
                cont, sub, evt, all_padded, context=context, overnight_flags=overnight
            )
            self.assertEqual(tuple(out_padded.shape), (batch, horizons))
            self.assertTrue(bool(torch.isfinite(out_padded).all()))

            # Mutating padded slots must not change the prediction at all.
            padded_slots = ~valid
            self.assertTrue(bool(padded_slots.any()))
            cont_mut = cont.clone()
            sub_mut = sub.clone()
            evt_mut = evt.clone()
            cont_mut[padded_slots] = (
                torch.randn(
                    int(padded_slots.sum()), offer_seq.N_OFFER_CONT_CHANNELS
                )
                * 50.0
            )
            sub_mut[padded_slots] = 3
            evt_mut[padded_slots] = 11
            out_mut = net(
                cont_mut,
                sub_mut,
                evt_mut,
                valid,
                context=context,
                overnight_flags=overnight,
            )
            self.assertLess(float((out_mut - out).abs().max()), 1e-6)


class OfferSeqBenchmarkTests(unittest.TestCase):
    """Synthetic end-to-end walk through the frozen-cutoff benchmark."""

    def test_offer_seq_10d_benchmark_synthetic_end_to_end(self) -> None:
        fixture = shared_fixture()
        report = offer_seq.run_offer_seq_10d_benchmark(
            tape=fixture["tape"],
            dataset=fixture["dataset"],
            horizons=("30m", "60m"),
            test_days=1,
            seq_len=32,
            epochs=2,
            n_jobs=2,
        )
        self.assertEqual(report["horizons"], ["30m", "60m"])
        self.assertEqual(report["seq_len"], 32)
        self.assertGreater(report["splits"]["n_train"], 0)
        self.assertGreater(report["splits"]["n_eval"], 0)

        overall = report["evaluation"]["overall"]
        self.assertEqual(sorted(overall), sorted(offer_seq.STRATEGIES))
        for strategy in offer_seq.STRATEGIES:
            metrics = overall[strategy]
            self.assertGreater(metrics["n"], 0, msg=f"{strategy} has no rows")
            for key in ("mae_bps", "zero_mae_bps", "skill_pct", "mae_toman"):
                self.assertIsNotNone(metrics[key], msg=f"{strategy}.{key} missing")
                self.assertTrue(
                    math.isfinite(float(metrics[key])),
                    msg=f"{strategy}.{key} not finite: {metrics[key]}",
                )
            if metrics["dir_acc"] is not None:
                self.assertGreaterEqual(float(metrics["dir_acc"]), 0.0)
                self.assertLessEqual(float(metrics["dir_acc"]), 1.0)

        per_horizon = report["evaluation"]["per_horizon"]
        for horizon in ("30m", "60m"):
            self.assertIn(horizon, per_horizon)
            for slice_name in ("all", "intraday", "overnight", "nonoverlapping"):
                self.assertIn(slice_name, per_horizon[horizon])
                for strategy in offer_seq.STRATEGIES:
                    metrics = per_horizon[horizon][slice_name][strategy]
                    self.assertIn("mae_bps", metrics)

        self.assertTrue(report["blend_weights"])
        for horizon, sessions in report["blend_weights"].items():
            self.assertIn("intraday", sessions, msg=horizon)
            self.assertIn("overnight", sessions, msg=horizon)
            for session, weight in sessions.items():
                self.assertGreaterEqual(float(weight), 0.0, msg=f"{horizon} {session}")
                self.assertLessEqual(float(weight), 1.0, msg=f"{horizon} {session}")

        for arm in ("offer_seq_pure", "offer_seq_hybrid"):
            entry = report["latency_ms"][arm]
            self.assertGreater(float(entry["bars_1"]), 0.0)
            self.assertGreater(float(entry["bars_32"]), 0.0)
            self.assertIn("n_parameters", report["models"][arm])
            self.assertGreater(report["models"][arm]["n_parameters"], 0)

        with tempfile.TemporaryDirectory(prefix="offer-seq-report-") as tmp:
            out_dir = Path(tmp)
            json_path, md_path = offer_seq.save_offer_seq_report(out_dir, report)
            self.assertTrue(json_path.exists())
            self.assertTrue(md_path.exists())
            self.assertEqual(json_path.name, "offer_seq_10d_report.json")
            self.assertEqual(md_path.name, "offer_seq_10d_report.md")

            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertIn("evaluation", payload)
            self.assertEqual(
                sorted(payload["evaluation"]["overall"]), sorted(offer_seq.STRATEGIES)
            )

            markdown = md_path.read_text(encoding="utf-8")
            self.assertIn("Direct Offer-Sequence Neural Shadow", markdown)
            self.assertIn("bubble_v2_lgbm", markdown)
            self.assertIn("offer_seq_hybrid", markdown)
            self.assertIn("v2_plus_offer_seq", markdown)
            self.assertGreater(len(markdown.splitlines()), 20)


if __name__ == "__main__":
    unittest.main()


