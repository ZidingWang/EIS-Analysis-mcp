from functools import lru_cache

import numpy as np
from scipy.integrate import quad_vec
from scipy.linalg import eigh, svd, toeplitz
from scipy.optimize import lsq_linear, nnls


class DRTConfig(object):
    """Configuration for non-negative Tikhonov regularized RBF DRT."""

    def __init__(
        self,
        lambda_value=1e-3,
        lambda_selection="mgcv",
        lambda_min=1e-7,
        lambda_max=1.0,
        lambda_count=41,
        n_tau=750,
        tau_min=None,
        tau_max=None,
        tau_padding_decades=0.5,
        regularization_order=1,
        basis_function="gaussian",
        shape_factor=0.5,
        n_basis=None,
        polarization_removal="none",
        boundary_suppression_factor=0.0,
        nonnegative=True,
        fit_r_inf=True,
        fit_inductance=True,
        weighting="modulus",
        normalization="polarization_resistance",
        max_nfev=50000,
    ):
        self.lambda_value = float(lambda_value)
        self.lambda_selection = str(lambda_selection or "fixed").lower()
        self.lambda_min = float(lambda_min)
        self.lambda_max = float(lambda_max)
        self.lambda_count = int(lambda_count)
        self.n_tau = int(n_tau)
        self.tau_min = tau_min
        self.tau_max = tau_max
        self.tau_padding_decades = float(tau_padding_decades)
        self.regularization_order = int(regularization_order)
        self.basis_function = basis_function
        # FWHM = log(tau) spacing / shape_factor.
        self.shape_factor = float(shape_factor)
        self.n_basis = None if n_basis in (None, "", 0) else int(n_basis)
        self.polarization_removal = polarization_removal
        self.boundary_suppression_factor = float(boundary_suppression_factor)
        self.nonnegative = bool(nonnegative)
        self.fit_r_inf = bool(fit_r_inf)
        self.fit_inductance = bool(fit_inductance)
        self.weighting = weighting
        self.normalization = str(normalization or "none").lower()
        self.max_nfev = int(max_nfev)

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        return cls(
            lambda_value=data.get("lambda_value", data.get("lambda", 1e-3)),
            lambda_selection=data.get("lambda_selection", "mgcv"),
            lambda_min=data.get("lambda_min", 1e-7),
            lambda_max=data.get("lambda_max", 1.0),
            lambda_count=data.get("lambda_count", 41),
            n_tau=data.get("n_tau", 750),
            tau_min=data.get("tau_min"),
            tau_max=data.get("tau_max"),
            tau_padding_decades=data.get("tau_padding_decades", 0.5),
            regularization_order=data.get("regularization_order", 1),
            basis_function=data.get("basis_function", "gaussian"),
            shape_factor=data.get("shape_factor", 0.5),
            n_basis=data.get("n_basis"),
            polarization_removal=data.get("polarization_removal", "none"),
            boundary_suppression_factor=data.get("boundary_suppression_factor", 0.0),
            nonnegative=data.get("nonnegative", True),
            fit_r_inf=data.get("fit_r_inf", True),
            fit_inductance=data.get("fit_inductance", True),
            weighting=data.get("weighting", "modulus"),
            normalization=data.get("normalization", "polarization_resistance"),
            max_nfev=data.get("max_nfev", 50000),
        )


class DRTResult(object):
    def __init__(self, tau, gamma, weights, r_inf, inductance, z_fit, success,
                 message, cost, lambda_value, lambda_selection, lambda_score,
                 normalization_ohm, n_basis, supported_tau_min, supported_tau_max):
        self.tau = tau
        self.gamma = gamma
        self.weights = weights
        self.r_inf = r_inf
        self.inductance = inductance
        self.z_fit = z_fit
        self.success = bool(success)
        self.message = message
        self.cost = float(cost)
        self.lambda_value = float(lambda_value)
        self.lambda_selection = str(lambda_selection)
        self.lambda_score = None if lambda_score is None else float(lambda_score)
        self.normalization_ohm = float(normalization_ohm)
        self.n_basis = int(n_basis)
        self.supported_tau_min = float(supported_tau_min)
        self.supported_tau_max = float(supported_tau_max)
        self.total_polarization_resistance = float(np.sum(gamma * weights))

    def frame(self):
        import pandas as pd
        supported = (self.tau >= self.supported_tau_min) & (self.tau <= self.supported_tau_max)
        return pd.DataFrame({
            "tau_s": self.tau,
            "log_tau": np.log(self.tau),
            "gamma_ohm": self.gamma,
            "integration_weight": self.weights,
            "frequency_supported": supported,
        })


def solve_drt(freq_hz, z, config=None):
    """Solve combined real/imaginary TR-RBF DRT on a frequency-derived grid."""
    config = config or DRTConfig()
    freq_hz = np.asarray(freq_hz, dtype=float)
    z = np.asarray(z, dtype=complex)
    _validate_eis(freq_hz, z)
    _validate_config(config)

    # Numerical assembly expects decreasing frequency; restore the input order below.
    order = np.argsort(-freq_hz, kind='stable')
    restore = np.argsort(order)
    freq_hz, z = freq_hz[order], z[order]

    omega = 2.0 * np.pi * freq_hz
    supported_tau_min, supported_tau_max = _supported_tau_bounds(freq_hz, config)
    tau = build_tau_grid(freq_hz, config)
    weights = integration_weights(np.log(tau))
    coeff_tau = _build_coefficient_tau_grid(freq_hz, supported_tau_min, supported_tau_max, config)
    output_basis, kernel, gram = build_rbf_system(freq_hz, coeff_tau, tau, config)
    n_drt_variables = int(output_basis.shape[1])

    normalization_ohm = _normalization_scale(z, config.normalization)
    z_normalized = z / normalization_ohm
    inductance_reference = normalization_ohm / float(np.max(omega))
    data_matrix, data_target = _build_linear_system(
        kernel, omega, z_normalized, config, normalization_ohm, inductance_reference
    )
    data_matrix, data_target = _apply_weighting(data_matrix, data_target, z_normalized, config.weighting)
    penalty = np.zeros((data_matrix.shape[1], data_matrix.shape[1]))
    penalty[:n_drt_variables, :n_drt_variables] = gram
    boundary = _boundary_matrix(output_basis, data_matrix.shape[1], config)
    if boundary.size:
        penalty += boundary.T @ boundary

    lambda_value, lambda_score = select_lambda(data_matrix, data_target, penalty, config)
    x, success, message, cost = solve_quadratic(
        data_matrix, data_target, penalty, lambda_value, n_drt_variables, config)

    gamma_coeff = x[:n_drt_variables]
    gamma = normalization_ohm * np.dot(output_basis, gamma_coeff)
    cursor = n_drt_variables
    r_inf = 0.0
    inductance = 0.0
    if config.fit_r_inf:
        r_inf = float(x[cursor] * normalization_ohm)
        cursor += 1
    if config.fit_inductance:
        inductance = float(x[cursor] * inductance_reference)
    z_fit = normalization_ohm * np.dot(kernel, gamma_coeff) + r_inf + 1j * omega * inductance
    z_fit = z_fit[restore]

    return DRTResult(
        tau, gamma, weights, r_inf, inductance, z_fit, success, message, cost,
        lambda_value, config.lambda_selection, lambda_score, normalization_ohm,
        n_drt_variables, supported_tau_min, supported_tau_max,
    )


def _debye(log_omega_tau):
    # Evaluate 1 / (1 + j omega tau) without exponentiating large positive values.
    inverse = np.exp(-np.abs(log_omega_tau))
    square = inverse**2
    real = np.where(log_omega_tau <= 0, 1.0, square)
    return (real - 1j * inverse) / (1.0 + square)


def _integrate_gaussians(log_omega_tau, width):
    # Integrate the real and imaginary Gaussian RBF kernels together.
    # Scaling the integration variable resolves narrow bases without losing
    # the Gaussian tails or overflowing the Debye kernel.
    def integrand(u):
        return np.exp(-u**2) * _debye(log_omega_tau + u / width)

    kernel, _ = quad_vec(integrand, -12.0, 12.0, epsabs=1e-10,
                         epsrel=1e-10, norm="max")
    return kernel / width


@lru_cache(maxsize=8)
def _assembled_kernel(frequencies, centers, width):
    log_omega = np.log(frequencies) + np.log(2.0 * np.pi)
    log_tau = np.log(centers)
    if width is None:
        return _debye(log_omega[:, None] + log_tau) * integration_weights(log_tau)

    # On matching log grids the impedance integral depends only on the diagonal.
    freq_spacing = -np.diff(log_omega)
    tau_spacing = np.diff(log_tau)
    if (log_omega.size == log_tau.size
            and np.allclose(freq_spacing, tau_spacing[0], rtol=1e-8, atol=1e-12)
            and np.allclose(tau_spacing, tau_spacing[0], rtol=1e-8, atol=1e-12)):
        edge_nodes = np.r_[log_omega + log_tau[0], log_omega[0] + log_tau[1:]]
        edge_values = _integrate_gaussians(edge_nodes, width)
        column = edge_values[:log_omega.size]
        return toeplitz(column, np.r_[column[0], edge_values[log_omega.size:]])

    return _integrate_gaussians(log_omega[:, None] + log_tau, width)


def _regularization_gram(log_tau, width, order):
    if width is None:
        if order == 0:
            return np.diag(integration_weights(log_tau))
        differences = np.diff(np.eye(log_tau.size), n=order, axis=0)
        spacing = np.diff(log_tau)[:differences.shape[0]]
        differences /= spacing[:, None]**order
        if order == 2:
            differences[[0, -1]] *= 2.0
        return differences.T @ differences

    # Inner products of the Gaussian basis and its first two derivatives.
    separation_sq = (width * (log_tau[:, None] - log_tau))**2
    overlap = np.sqrt(np.pi / 2.0) * np.exp(-0.5 * separation_sq)
    if order == 1:
        return width * (1.0 - separation_sq) * overlap
    if order == 2:
        return width**3 * (3.0 - 6.0 * separation_sq + separation_sq**2) * overlap
    return overlap / width


def build_rbf_system(freq_hz, coeff_tau, output_tau, config):
    name = str(config.basis_function or "gaussian").lower()
    log_output = np.log(output_tau)
    log_coeff = np.log(coeff_tau)
    if name == "gaussian":
        width = 2.0 * np.sqrt(np.log(2.0)) * config.shape_factor / np.mean(np.diff(log_coeff))
        output_basis = np.exp(-(width * (log_output[:, None] - log_coeff))**2)
    elif name in ("delta", "dirac", "identity", "none"):
        width = None
        output_basis = np.column_stack([
            np.interp(log_output, log_coeff, column, left=0.0, right=0.0)
            for column in np.eye(coeff_tau.size)
        ])
    else:
        raise ValueError("Unsupported DRT basis_function: %s" % config.basis_function)

    order = config.regularization_order
    if order not in (0, 1, 2):
        raise ValueError("regularization_order must be 0, 1, or 2")
    kernel = _assembled_kernel(tuple(freq_hz), tuple(coeff_tau), width)
    return output_basis, kernel, _regularization_gram(log_coeff, width, order)


def _penalty_factor(penalty):
    # Gram matrices may acquire small negative eigenvalues from roundoff.
    values, vectors = eigh(penalty)
    return np.sqrt(np.maximum(values, 0.0))[:, None] * vectors.T


def _scaled_design(matrix, regularizer, lambda_value):
    augmented = np.vstack((matrix, np.sqrt(lambda_value) * regularizer))
    column_norms = np.linalg.norm(augmented, axis=0)
    column_norms[column_norms == 0.0] = 1.0
    return augmented / column_norms, column_norms


def _cross_validation(design, target, trace_multiplier):
    # The upper rows of the retained left singular vectors give the data-space
    # smoother of the augmented least-squares system, including singular designs.
    left, singular_values, _ = svd(design, full_matrices=False)
    tolerance = np.finfo(float).eps * max(design.shape) * singular_values[0]
    observed = left[:target.size, singular_values > tolerance]
    residual = target - observed @ (observed.T @ target)
    degrees_of_freedom = np.sum(observed**2)
    denominator = 1.0 - trace_multiplier * degrees_of_freedom / target.size
    if abs(denominator) <= np.finfo(float).eps:
        return np.inf
    return np.mean(residual**2) / denominator**2


def select_lambda(data_matrix, target, penalty, config):
    method = str(config.lambda_selection or "fixed").lower()
    if method in ("fixed", "manual", "none"):
        return max(float(config.lambda_value), 0.0), None
    if method not in ("gcv", "mgcv"):
        raise ValueError("lambda_selection must be 'mgcv', 'gcv', or 'fixed'")
    if not 0 < config.lambda_min < config.lambda_max:
        raise ValueError("lambda bounds must be positive and increasing")
    if config.lambda_count < 3:
        raise ValueError("lambda_count must be at least 3")

    regularizer = _penalty_factor(penalty)
    trace_multiplier = 1.0
    if method == "mgcv":
        trace_multiplier = 1.3 if target.size < 50 else 2.0
    values = np.geomspace(config.lambda_min, config.lambda_max, config.lambda_count)
    scores = []
    for value in values:
        design, _ = _scaled_design(data_matrix, regularizer, value)
        score = _cross_validation(design, target, trace_multiplier)
        scores.append(score if np.isfinite(score) else np.inf)
    index = int(np.argmin(scores))
    if not np.isfinite(scores[index]):
        raise ValueError("Unable to select a finite DRT regularization score")
    return float(values[index]), float(scores[index])


def solve_quadratic(data_matrix, target, penalty, lambda_value, n_drt, config):
    regularizer = _penalty_factor(penalty)
    design, col_scale = _scaled_design(data_matrix, regularizer, lambda_value)
    observations = np.r_[target, np.zeros(regularizer.shape[0])]
    max_iterations = max(1, config.max_nfev)
    # The nonnegative quadratic objective is the residual norm of the
    # augmented real/imaginary system. Use mixed bounds for signed DRT.
    if config.nonnegative:
        try:
            coefficients, residual_norm = nnls(design, observations, maxiter=max_iterations)
        except (RuntimeError, np.linalg.LinAlgError):
            pass  # The bounded solver can still provide its best iterate.
        else:
            return (coefficients / col_scale, True, "The first-order optimality measure is less than `tol`.",
                    0.5 * float(residual_norm)**2)

    lower = np.zeros(data_matrix.shape[1])
    if not config.nonnegative:
        lower[:n_drt] = -np.inf

    if np.all(np.isneginf(lower)):
        scaled_coefficients = np.linalg.lstsq(design, observations, rcond=None)[0]
        success = True
        message = "Solved by signed TR-RBF least squares."
    else:
        result = lsq_linear(
            design, observations, bounds=(lower, np.inf), method="bvls",
            tol=1e-12, max_iter=max_iterations,
        )
        scaled_coefficients = result.x
        success = result.success
        message = result.message
    residual = design @ scaled_coefficients - observations
    cost = 0.5 * float(residual @ residual)
    return scaled_coefficients / col_scale, success, message, cost


def build_tau_grid(freq_hz, config):
    supported_min, supported_max = _supported_tau_bounds(freq_hz, config)
    padding = max(float(getattr(config, "tau_padding_decades", 0.5)), 0.0)
    tau_min = supported_min / (10.0 ** padding)
    tau_max = supported_max * (10.0 ** padding)
    if config.n_tau < 3:
        raise ValueError("n_tau must be at least 3")
    return np.logspace(np.log10(tau_min), np.log10(tau_max), config.n_tau)


def integration_weights(log_tau):
    log_tau = np.asarray(log_tau, dtype=float)
    if log_tau.size < 2:
        raise ValueError("At least two tau points are required")
    weights = np.empty_like(log_tau)
    weights[0] = 0.5 * (log_tau[1] - log_tau[0])
    weights[-1] = 0.5 * (log_tau[-1] - log_tau[-2])
    if log_tau.size > 2:
        weights[1:-1] = 0.5 * (log_tau[2:] - log_tau[:-2])
    return weights


def _supported_tau_bounds(freq_hz, config):
    positive = np.asarray(freq_hz, dtype=float)
    positive = positive[positive > 0]
    if positive.size == 0:
        raise ValueError("All frequencies must be positive")
    tau_min = config.tau_min
    tau_max = config.tau_max
    if tau_min is None:
        tau_min = 1.0 / (2.0 * np.pi * float(np.max(positive)))
    if tau_max is None:
        tau_max = 1.0 / (2.0 * np.pi * float(np.min(positive)))
    tau_min, tau_max = float(tau_min), float(tau_max)
    if tau_min <= 0 or tau_max <= 0:
        raise ValueError("tau_min and tau_max must be positive")
    if tau_min >= tau_max:
        raise ValueError("tau_min must be smaller than tau_max")
    return tau_min, tau_max


def _build_coefficient_tau_grid(freq_hz, tau_min, tau_max, config):
    natural = np.sort(np.unique(1.0 / (2.0 * np.pi * np.asarray(freq_hz, dtype=float))))
    natural = natural[(natural >= tau_min) & (natural <= tau_max)]
    if config.n_basis is None:
        return natural if natural.size >= 3 else np.logspace(np.log10(tau_min), np.log10(tau_max), 3)
    if config.n_basis < 3:
        raise ValueError("n_basis must be at least 3 when provided")
    return np.logspace(np.log10(tau_min), np.log10(tau_max), int(config.n_basis))


def _normalization_scale(z, method):
    if method in (None, "none", "None"):
        return 1.0
    if method not in ("polarization_resistance", "polarization", "r_pol"):
        raise ValueError("Unsupported DRT normalization: %s" % method)
    real = np.real(z)
    candidates = [
        abs(float(real[-1] - real[0])), float(np.ptp(real)),
        float(np.percentile(np.abs(z - z[0]), 90.0)), float(np.median(np.abs(z))),
    ]
    finite = [value for value in candidates if np.isfinite(value) and value > 1e-30]
    return max(finite[0] if finite else 1.0, 1e-30)


def _build_linear_system(kernel, omega, z_normalized, config, scale, inductance_reference):
    real_cols, imag_cols = [np.real(kernel)], [np.imag(kernel)]
    if config.fit_r_inf:
        real_cols.append(np.ones((kernel.shape[0], 1)))
        imag_cols.append(np.zeros((kernel.shape[0], 1)))
    if config.fit_inductance:
        normalized_l_column = omega * inductance_reference / scale
        real_cols.append(np.zeros((kernel.shape[0], 1)))
        imag_cols.append(normalized_l_column[:, np.newaxis])
    matrix = np.vstack([np.hstack(real_cols), np.hstack(imag_cols)])
    target = np.concatenate([np.real(z_normalized), np.imag(z_normalized)])
    return matrix, target


def _apply_weighting(matrix, target, z, weighting):
    if weighting in (None, "none", "None"):
        return matrix, target
    if weighting != "modulus":
        raise ValueError("DRT only supports weighting='modulus' or 'none'")
    point_scale = 1.0 / np.maximum(np.abs(z), 1e-12)
    row_scale = np.concatenate([point_scale, point_scale])
    return matrix * row_scale[:, None], target * row_scale


def _boundary_matrix(output_basis, n_variables, config):
    if not _uses_boundary_suppression(config) or config.boundary_suppression_factor <= 0:
        return np.zeros((0, n_variables))
    boundary = np.zeros((2, n_variables))
    boundary[0, : output_basis.shape[1]] = np.sqrt(config.boundary_suppression_factor) * output_basis[0]
    boundary[1, : output_basis.shape[1]] = np.sqrt(config.boundary_suppression_factor) * output_basis[-1]
    return boundary


def _uses_boundary_suppression(config):
    value = str(config.polarization_removal or "").lower()
    return value in ("ignore", "ignore_polarization", "ignore-polarization", "boundary_suppression",
                     "boundary-suppression", "remove_boundary", "remove-boundary")


def _validate_config(config):
    if config.n_tau < 3:
        raise ValueError("n_tau must be at least 3")
    if not np.isfinite(config.shape_factor) or config.shape_factor <= 0:
        raise ValueError("shape_factor/FWHM coefficient must be positive")


def _validate_eis(freq_hz, z):
    if freq_hz.ndim != 1 or z.ndim != 1:
        raise ValueError("freq_hz and z must be one-dimensional arrays")
    if freq_hz.size != z.size:
        raise ValueError("freq_hz and z must have the same length")
    if freq_hz.size < 3:
        raise ValueError("At least three EIS points are required")
    if np.any(freq_hz <= 0):
        raise ValueError("All frequencies must be positive")
    if not np.all(np.isfinite(freq_hz)) or not np.all(np.isfinite(z)):
        raise ValueError("EIS data must be finite")
