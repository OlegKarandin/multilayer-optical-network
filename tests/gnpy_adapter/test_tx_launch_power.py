"""Step TX (S2-3 + S3-9): the transponder launch power (which sets the TX-OSNR
noise floor, noise_tx = tx_power / tx_osnr_linear) is a separate parameter from the
power at which a channel reaches the first ROADM (pch).

build_si_for_loading must build gnpy's `tx_power` from a dedicated
`tx_launch_power_dbm` (default 0 dBm, the standard coherent transponder
reference), not from pch, so that a weak channel does not get a lower noise floor.
"""
from multilayer_optical_network.gnpy_adapter.loading import Channel, LoadingState
from multilayer_optical_network.gnpy_adapter.translate import build_si_for_loading

LOADING = LoadingState((Channel(193.4e12, 100e9, None, "M"),))


def test_a_transmitter_sends_0_dbm_unless_told_otherwise():
    si = build_si_for_loading(LOADING, baud_rate=87.5e9, roll_off=0.15)
    # tx_power (launch noise floor) defaults to 0 dBm = 1e-3 W ...
    assert abs(float(si.tx_power[0]) - 1e-3) < 1e-12, (
        f"tx_power must be the 0 dBm launch reference, got {float(si.tx_power[0]):.3e} W"
    )
    # ... and the first ROADM receives as much, to bring it down to its own target.
    assert abs(float(si.signal[0]) - 1e-3) < 1e-12


def test_tx_power_scales_with_launch_param_independent_of_pch():
    si_a = build_si_for_loading(LOADING, baud_rate=87.5e9, roll_off=0.15,
                                tx_power_dbm=-20.0, tx_launch_power_dbm=-10.0)
    si_b = build_si_for_loading(LOADING, baud_rate=87.5e9, roll_off=0.15,
                                tx_power_dbm=-5.0, tx_launch_power_dbm=-10.0)
    # Changing pch (tx_power_dbm) leaves the TX noise floor untouched ...
    assert float(si_a.tx_power[0]) == float(si_b.tx_power[0])
    # ... and tx_power tracks the launch parameter (-10 dBm = 1e-4 W).
    assert abs(float(si_a.tx_power[0]) - 1e-4) < 1e-12
