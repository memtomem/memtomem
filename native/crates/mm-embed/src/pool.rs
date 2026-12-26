//! Pooling and normalisation with NumPy's order of floating-point operations.

use crate::ort::Tensor;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pooling {
    /// Mean over the attention mask.
    Mean,
    /// The first token.
    Cls,
    /// The output is already one vector per input.
    Sentence,
}

/// `np.add.reduce` over a contiguous axis: pairwise, with NumPy's block of 128 and 8 lanes.
macro_rules! pairwise {
    ($name:ident, $t:ty) => {
        fn $name(a: &[$t]) -> $t {
            let n = a.len();
            if n < 8 {
                // NumPy starts from -0.0 so that a sum of negative zeros keeps its sign.
                return a.iter().fold(-0.0, |sum, x| sum + x);
            }
            if n <= 128 {
                let mut r = [0.0; 8];
                r.copy_from_slice(&a[..8]);
                let mut chunks = a[8..].chunks_exact(8);
                for chunk in &mut chunks {
                    for (lane, x) in r.iter_mut().zip(chunk) {
                        *lane += x;
                    }
                }
                let sum = ((r[0] + r[1]) + (r[2] + r[3])) + ((r[4] + r[5]) + (r[6] + r[7]));
                return chunks.remainder().iter().fold(sum, |sum, x| sum + x);
            }
            let mut half = n / 2;
            half -= half % 8;
            $name(&a[..half]) + $name(&a[half..])
        }
    };
}
pairwise!(pairwise_f64, f64);
pairwise!(pairwise_f32, f32);

/// `x / max(norm(x), 1e-12)`, in f64 for a mean and in the model's own f32 otherwise.
fn normalize_f64(v: &[f64]) -> Vec<f32> {
    let squares: Vec<f64> = v.iter().map(|x| x * x).collect();
    let norm = pairwise_f64(&squares).sqrt().max(1e-12);
    v.iter().map(|x| (x / norm) as f32).collect()
}

fn normalize_f32(v: &[f32]) -> Vec<f32> {
    let squares: Vec<f32> = v.iter().map(|x| x * x).collect();
    let norm = pairwise_f32(&squares).sqrt().max(1e-12);
    v.iter().map(|x| x / norm).collect()
}

/// One unit vector per row. `mask` is the attention mask, rows by sequence length.
pub fn vectors(output: &Tensor, mask: &[i64], pooling: Pooling) -> Result<Vec<Vec<f32>>, String> {
    let unexpected = || format!("unexpected model output shape {:?}", output.shape);
    if pooling == Pooling::Sentence {
        let [_, dim] = output.shape[..] else {
            return Err(unexpected());
        };
        if dim == 0 {
            return Err(unexpected());
        }
        return Ok(output.data.chunks_exact(dim).map(normalize_f32).collect());
    }
    let [rows, len, dim] = output.shape[..] else {
        return Err(unexpected());
    };
    if len == 0 || dim == 0 || mask.len() != rows * len {
        return Err(unexpected());
    }
    let rows = output
        .data
        .chunks_exact(len * dim)
        .zip(mask.chunks_exact(len));
    Ok(rows
        .map(|(tokens, mask)| match pooling {
            Pooling::Cls => normalize_f32(&tokens[..dim]),
            _ => {
                let mut sum = vec![0f64; dim];
                for (token, _) in tokens.chunks_exact(dim).zip(mask).filter(|(_, m)| **m != 0) {
                    for (total, x) in sum.iter_mut().zip(token) {
                        *total += f64::from(*x);
                    }
                }
                let count = (mask.iter().sum::<i64>() as f64).max(1e-9);
                normalize_f64(&sum.iter().map(|x| x / count).collect::<Vec<_>>())
            }
        })
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mean_skips_padding() {
        let output = Tensor {
            data: vec![3.0, 0.0, 0.0, 4.0, 9.0, 9.0],
            shape: vec![1, 3, 2],
        };
        let v = vectors(&output, &[1, 1, 0], Pooling::Mean).unwrap();
        assert_eq!(v, vec![vec![0.6, 0.8]]);
    }

    #[test]
    fn cls_takes_the_first_token() {
        let output = Tensor {
            data: vec![0.0, 2.0, 5.0, 5.0],
            shape: vec![1, 2, 2],
        };
        assert_eq!(
            vectors(&output, &[1, 1], Pooling::Cls).unwrap(),
            vec![vec![0.0, 1.0]]
        );
    }

    #[test]
    fn a_wrong_shape_is_an_error() {
        let output = Tensor {
            data: vec![0.0; 4],
            shape: vec![2, 2],
        };
        assert!(vectors(&output, &[1, 1], Pooling::Mean).is_err());
        assert!(vectors(&output, &[1], Pooling::Sentence).is_ok());
    }
}
