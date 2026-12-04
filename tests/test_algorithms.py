import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from numpy.testing import assert_allclose
from scipy.integrate import quad
from scipy.optimize import nnls

from eis_ecm_drt.choices import analysis_choices_payload, DRT_PRESETS
from eis_ecm_drt.drt import DRTConfig, build_rbf_system, solve_drt, solve_quadratic
from eis_ecm_drt.ecm import ECMConfig, fit_ecm, PUBLIC_ECM_MODEL_IDS
from eis_ecm_drt.mcp_server import create_mcp_server, MCP_INSTRUCTIONS
from eis_ecm_drt.pipeline import analyze_batch


def spectrum():
    f = np.logspace(5, -2, 51)
    w = 2 * np.pi * f
    z = 0.012 + 0.028 / (1 + 1j*w*0.008) + 0.041 / (1 + 1j*w*0.8) + 1j*w*2e-7
    return f, z


class Algorithms(unittest.TestCase):
    def test_ecm_recovers_resistances_and_time_constants(self):
        f, z = spectrum()
        result = fit_ecm(f, z, ECMConfig(model='L-R0-2RC', max_nfev=1000))
        self.assertTrue(result.success)
        self.assertLess(result.metrics['relative_rmse'], 1e-7)
        assert_allclose([result.parameters[n] for n in ['R0', 'R1', 'R2', 'L1']],
                        [0.012, 0.028, 0.041, 2e-7], rtol=1e-5)
        assert_allclose([result.parameters['R1']*result.parameters['C1'],
                         result.parameters['R2']*result.parameters['C2']], [0.008, 0.8], rtol=1e-5)

    def test_ecm_cpe_and_warburg_all_public_models(self):
        f, _ = spectrum()
        jw = 2j*np.pi*f
        rq = 1 / (1/0.035 + 0.8*jw**0.83)
        rq2 = 1 / (1/0.044 + 1.9*jw**0.72)
        rwq = 1 / (1/(0.044 + 0.005/np.sqrt(jw)) + 1.9*jw**0.72)
        rc = 0.035 / (1 + jw*0.014)
        rc2 = 0.044 / (1 + jw*0.4)
        arcs = [rwq, rq, rc, rc+rc2, rq+rq2, rq+rwq]
        for model, arc in zip(PUBLIC_ECM_MODEL_IDS, arcs):
            with self.subTest(model=model):
                result = fit_ecm(f, 0.012+jw*2e-7+arc, ECMConfig(model=model, max_nfev=1000))
                self.assertTrue(result.success)
                self.assertLess(result.metrics['relative_rmse'], 1e-5)

    def test_ecm_weighting_and_bounds(self):
        f, _ = spectrum()
        z = .012 + .03/(1+2j*np.pi*f*.02)
        bounds = {'R0': [.011, .013], 'R1': [.025, .035], 'C1': [.5, .8]}
        for weighting in ['none', 'modulus', 'real-imag']:
            result = fit_ecm(f, z, ECMConfig(model='R0-RC', weighting=weighting,
                                           bounds=bounds, max_nfev=1000))
            self.assertTrue(result.success)
            self.assertLess(result.metrics['relative_rmse'], 1e-6)
            for key, (lower, upper) in bounds.items():
                self.assertTrue(lower <= result.parameters[key] <= upper)
        with self.assertRaises(KeyError):
            fit_ecm(f, z, ECMConfig(bounds={'UNKNOWN': [0, 1]}))

    def test_ecm_default_bounds_fit_microohm_spectrum(self):
        f = np.geomspace(100, 0.001, 51)
        rs, rct, cdl = 1.2e-5, 2.8e-5, 2.5e4
        z = rs + rct / (1 + 2j * np.pi * f * rct * cdl)
        result = fit_ecm(f, z, ECMConfig(model="R0-RC"))
        self.assertTrue(result.success)
        self.assertLess(result.metrics["relative_rmse"], 1e-7)
        self.assertAlmostEqual(result.parameters["C1"] / cdl, 1.0, places=5)

    def test_ecm_evaluation_limit_preserves_result(self):
        f, z = spectrum()
        result = fit_ecm(f, z, ECMConfig(model='L-R0-2RC', max_nfev=1,
                                       acceptable_relative_rmse=0))
        self.assertFalse(result.success)
        self.assertTrue(np.isfinite(result.cost))

    def test_ecm_process_order_preserves_distinct_user_bounds(self):
        f, z = spectrum()
        bounds = {'R1': [.04, .05], 'R2': [.025, .03]}
        result = fit_ecm(f, z, ECMConfig(model='L-R0-2RC', bounds=bounds,
            initial={'R1': .041, 'C1': .8/.041, 'R2': .028, 'C2': .008/.028}))
        self.assertLess(result.metrics['relative_rmse'], 1e-6)
        for key, (lower, upper) in bounds.items():
            self.assertTrue(lower <= result.parameters[key] <= upper)

    def test_kernel_matches_independent_integral_on_irregular_grid(self):
        f = np.array([1000., 31., 3.7, 0.2])
        centers = np.array([.0002, .004, .09, .7])
        config = DRTConfig(n_tau=37, shape_factor=.7)
        _, kernel, gram = build_rbf_system(f, centers, centers, config)
        epsilon = 2*np.sqrt(np.log(2))*.7/np.mean(np.diff(np.log(centers)))
        for i, j in [(0, 2), (1, 0), (3, 3)]:
            def density(u):
                return np.exp(-(epsilon*u)**2)/(1+2j*np.pi*f[i]*centers[j]*np.exp(u))
            expected = quad(lambda u: density(u).real, -50, 50)[0] + 1j*quad(lambda u: density(u).imag, -50, 50)[0]
            assert_allclose(kernel[i, j], expected, atol=2e-9, rtol=2e-8)
        self.assertGreaterEqual(np.linalg.eigvalsh(gram).min(), -1e-10)

    def test_quadratic_solution_matches_independent_nnls(self):
        rng = np.random.default_rng(7)
        design = rng.normal(size=(36, 8))
        target = rng.normal(size=36)
        derivative = rng.normal(size=(10, 8))
        penalty = derivative.T @ derivative
        config = DRTConfig(fit_r_inf=False, fit_inductance=False)
        x, success, _, cost = solve_quadratic(design, target, penalty, .03, 8, config)
        expected, residual_norm = nnls(np.vstack([design, np.sqrt(.03)*derivative]),
                                      np.r_[target, np.zeros(10)])
        self.assertTrue(success)
        assert_allclose(x, expected, atol=2e-5)
        self.assertAlmostEqual(cost, .5*residual_norm**2, places=7)

    def test_drt_recovers_spectrum_and_polarization(self):
        f, z = spectrum()
        result = solve_drt(f, z)
        self.assertTrue(result.success)
        self.assertLess(np.sqrt(np.mean(abs((result.z_fit-z)/z)**2)), .015)
        self.assertTrue(np.all(result.gamma >= -1e-10))
        self.assertAlmostEqual(result.r_inf, .012, delta=.0002)
        self.assertAlmostEqual(result.inductance, 2e-7, delta=2e-9)
        self.assertAlmostEqual(result.total_polarization_resistance, .069, delta=.003)

    def test_all_drt_presets(self):
        f, z = spectrum()
        for preset in DRT_PRESETS:
            with self.subTest(preset=preset['id']):
                result = solve_drt(f, z, DRTConfig.from_dict(preset['config']))
                self.assertTrue(result.success)
                self.assertEqual(len(result.tau), preset['config']['n_tau'])
                self.assertLess(np.sqrt(np.mean(abs((result.z_fit-z)/z)**2)), .025)

    def test_output_sampling_does_not_change_fitted_impedance(self):
        f, z = spectrum()
        a = solve_drt(f, z, DRTConfig(n_tau=100))
        b = solve_drt(f, z, DRTConfig(n_tau=1000, tau_padding_decades=1.5))
        assert_allclose(a.z_fit, b.z_fit, rtol=1e-10, atol=1e-12)
        self.assertEqual(a.lambda_value, b.lambda_value)

    def test_unsorted_duplicate_frequencies_restore_input_order(self):
        f, z = spectrum()
        indices = np.r_[np.arange(50, -1, -2), np.arange(1, 50, 2), 10]
        a = solve_drt(f[indices], z[indices], DRTConfig(lambda_selection='fixed'))
        self.assertTrue(a.success)
        self.assertLess(np.sqrt(np.mean(abs((a.z_fit-z[indices])/z[indices])**2)), .015)

    def test_custom_drt_flags_bases_and_regularization_orders(self):
        f = np.logspace(4, -2, 25)
        z = .01 + .04/(1+2j*np.pi*f*.05) + 2j*np.pi*f*1e-7
        for basis in ['gaussian', 'delta', 'none']:
            for order in [0, 1, 2]:
                for nonnegative in [True, False]:
                    with self.subTest(basis=basis, order=order, nonnegative=nonnegative):
                        result = solve_drt(f, z, DRTConfig(basis_function=basis,
                            regularization_order=order, nonnegative=nonnegative,
                            n_tau=120, n_basis=25, lambda_selection='fixed'))
                        self.assertTrue(result.success)
                        self.assertTrue(np.isfinite(result.cost))
        for r_flag, l_flag in [(True, False), (False, True), (False, False)]:
            result = solve_drt(f, z, DRTConfig(fit_r_inf=r_flag, fit_inductance=l_flag,
                nonnegative=False, lambda_selection='gcv', lambda_count=5))
            self.assertTrue(result.success)
            if not r_flag:
                self.assertEqual(result.r_inf, 0.)
            if not l_flag:
                self.assertEqual(result.inductance, 0.)

    def test_boundary_suppression_and_custom_tau_support(self):
        f, z = spectrum()
        result = solve_drt(f, z, DRTConfig(tau_min=1e-5, tau_max=10, n_basis=29,
            polarization_removal='boundary_suppression', boundary_suppression_factor=2,
            lambda_selection='fixed', normalization='none', weighting='none'))
        self.assertTrue(result.success)
        self.assertEqual(result.supported_tau_min, 1e-5)
        self.assertEqual(result.supported_tau_max, 10)

    def test_mcp_contract_and_choices_are_unchanged(self):
        expected = json.loads((Path(__file__).parent/'fixtures'/'mcp_contract.json').read_text(encoding='utf-8'))
        tools = create_mcp_server()._tool_manager.list_tools()
        actual = {'instructions': MCP_INSTRUCTIONS, 'tools': [
            {'name':t.name, 'description':t.description, 'parameters':t.parameters} for t in tools],
            'choices':analysis_choices_payload()}
        self.assertEqual(actual, expected)

    def test_mcp_confirmation_and_result_fields(self):
        server = create_mcp_server()
        f, z = spectrum()
        arguments = dict(frequency_hz=f.tolist(), z_real_ohm=z.real.tolist(), z_imag_ohm=z.imag.tolist())
        fit = server._tool_manager.get_tool('fit_ecm').fn
        drt = server._tool_manager.get_tool('calculate_drt').fn
        config = DRT_PRESETS[0]['config']
        with self.assertRaises(ValueError):
            fit(**arguments, ecm_model='L-R0-2RC')
        with self.assertRaises(ValueError):
            drt(**arguments, drt_config=config)
        ecm = fit(**arguments, ecm_model='L-R0-2RC', ecm_model_confirmed_by_user=True)
        result = drt(**arguments, drt_config=config, drt_config_confirmed_by_user=True)
        self.assertEqual(set(ecm), {'success','model_name','model','parameters','parameter_names',
            'parameter_order','zview_compatibility','metrics','message','reconstructed'})
        self.assertEqual(set(result), {'success','config','message','metrics','r_inf_ohm','inductance_h',
            'curve','frequency_supported_tau_range_s','peaks','reconstructed'})
        self.assertNotIn('://', json.dumps([ecm, result]))

    def test_batch_export_names_columns_and_plots(self):
        f, z = spectrum()
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            root = Path(folder)
            input_file = root/'spectrum.csv'
            np.savetxt(input_file, np.c_[f,z.real,z.imag], delimiter=',',
                       header='frequency_hz,z_real_ohm,z_imag_ohm', comments='')
            output = analyze_batch([str(input_file)], output_dir=str(root/'results'),
                ecm_config=ECMConfig(model='L-R0-2RC'),
                drt_config=DRTConfig(lambda_selection='fixed'), make_plots=True,
                continue_on_error=False)
            self.assertTrue(output['rows'][0]['success'])
            result = output['results'][0]
            for key in ['ecm','drt','drt_plot','ecm_plot']:
                self.assertGreater(Path(result['paths'][key]).stat().st_size, 20)
            self.assertEqual(list(result['drt'].frame().columns),
                ['tau_s','log_tau','gamma_ohm','integration_weight','frequency_supported'])
            self.assertEqual(list(result['ecm'].parameters_frame().columns),
                ['parameter','value','lower_bound','upper_bound'])
            readme = Path(output['readme_path']).read_text(encoding='utf-8')
            self.assertNotIn('://', readme)


if __name__ == '__main__':
    unittest.main(verbosity=2)
