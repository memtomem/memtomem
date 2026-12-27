//! `tokenizers::models::unigram::Unigram` over a flat trie: the same best path, without building
//! a map of every token at each start.

use tokenizers::{Result, Token};

/// `K_UNK_PENALTY`.
const UNKNOWN_PENALTY: f64 = 10.0;
const NO_TOKEN: u32 = u32::MAX;

/// The arrays of a trie whose nodes are numbered breadth first, so that the children of a node
/// follow one another, ordered by byte. Every number is little-endian.
///
/// | Array | Holds |
/// |---|---|
/// | `scores` | an `f64` for each token id |
/// | `first` | a `u32` for each node and one more: its first child |
/// | `tokens` | a `u32` for each node: the id of the token that ends there |
/// | `labels` | a byte for each node: the one that leads to it |
pub struct Unigram {
    data: Vec<u8>,
    size: usize,
    nodes: usize,
    unknown: Option<u32>,
    lowest: f64,
}

struct Step {
    /// The token, or the unknown one.
    id: u32,
    score: f64,
    start: Option<usize>,
}

impl Unigram {
    /// `vocab` in id order. `None` for a vocabulary that this form cannot hold.
    pub(crate) fn arrays(vocab: &[(String, f64)]) -> Option<(Vec<u8>, usize)> {
        u32::try_from(vocab.len()).ok().filter(|n| *n < NO_TOKEN)?;
        // The last of two equal tokens gives the id, as in the map the library builds.
        let mut sorted: Vec<(&[u8], u32)> = vocab
            .iter()
            .zip(0..)
            .map(|((token, _), id)| (token.as_bytes(), id))
            .collect();
        sorted.sort_unstable_by(|a, b| a.0.cmp(b.0).then(b.1.cmp(&a.1)));
        sorted.dedup_by(|later, kept| later.0 == kept.0);

        let (mut first, mut tokens, mut labels) = (Vec::new(), Vec::new(), vec![0_u8]);
        // The tokens below each node, in node order, with the depth of the node.
        let whole = 0..sorted.len();
        let mut level = Vec::from([whole]);
        let mut depth = 0;
        while !level.is_empty() {
            let mut next = Vec::new();
            for mut range in level {
                first.push(u32::try_from(labels.len()).ok()?);
                let ends = !range.is_empty() && sorted[range.start].0.len() == depth;
                tokens.push(if ends {
                    sorted[range.start].1
                } else {
                    NO_TOKEN
                });
                range.start += usize::from(ends);
                while !range.is_empty() {
                    let label = sorted[range.start].0[depth];
                    let width =
                        sorted[range.clone()].partition_point(|(token, _)| token[depth] == label);
                    labels.push(label);
                    next.push(range.start..range.start + width);
                    range.start += width;
                }
            }
            level = next;
            depth += 1;
        }
        first.push(u32::try_from(labels.len()).ok()?);

        let mut data = Vec::new();
        for (_, score) in vocab {
            data.extend(score.to_le_bytes());
        }
        for number in first.iter().chain(&tokens) {
            data.extend(number.to_le_bytes());
        }
        let nodes = labels.len();
        data.extend(labels);
        Some((data, nodes))
    }

    /// `data` as [`Unigram::arrays`] made it. `None` when the sizes do not fit together.
    pub(crate) fn new(
        data: Vec<u8>,
        size: usize,
        nodes: usize,
        unknown: Option<u32>,
    ) -> Option<Self> {
        let wanted = size
            .checked_mul(8)?
            .checked_add(nodes.checked_mul(9)?)?
            .checked_add(4)?;
        if data.len() != wanted
            || nodes == 0
            || unknown.is_some_and(|id| usize::try_from(id).is_ok_and(|id| id >= size))
        {
            return None;
        }
        let scores = data[..size * 8].as_chunks::<8>().0;
        let lowest = scores
            .iter()
            .map(|b| f64::from_le_bytes(*b))
            .fold(f64::INFINITY, |a, b| if b < a { b } else { a });
        Some(Self {
            data,
            size,
            nodes,
            unknown,
            lowest,
        })
    }

    pub fn len(&self) -> usize {
        self.size
    }

    pub fn is_empty(&self) -> bool {
        self.size == 0
    }

    fn number(&self, at: usize) -> u32 {
        let mut bytes = [0; 4];
        bytes.copy_from_slice(&self.data[at..at + 4]);
        u32::from_le_bytes(bytes)
    }

    fn score(&self, id: u32) -> f64 {
        let at = id as usize * 8;
        let mut bytes = [0; 8];
        bytes.copy_from_slice(&self.data[at..at + 8]);
        f64::from_le_bytes(bytes)
    }

    fn children(&self, node: usize) -> std::ops::Range<usize> {
        let at = self.size * 8 + node * 4;
        self.number(at) as usize..self.number(at + 4) as usize
    }

    fn labels(&self) -> &[u8] {
        &self.data[self.data.len() - self.nodes..]
    }

    fn token(&self, node: usize) -> Option<u32> {
        let id = self.number(self.size * 8 + (self.nodes + 1 + node) * 4);
        (id != NO_TOKEN).then_some(id)
    }

    fn child(&self, node: usize, byte: u8) -> Option<usize> {
        let range = self.children(node);
        let at = self.labels()[range.clone()].binary_search(&byte).ok()?;
        Some(range.start + at)
    }

    pub(crate) fn id(&self, token: &[u8]) -> Option<u32> {
        let end = token
            .iter()
            .try_fold(0, |node, byte| self.child(node, *byte))?;
        self.token(end)
    }

    /// Every token with its id.
    pub(crate) fn entries(&self) -> impl Iterator<Item = (String, u32)> + '_ {
        let mut waiting = vec![(0, Vec::new())];
        std::iter::from_fn(move || {
            loop {
                let (node, token) = waiting.pop()?;
                for child in self.children(node) {
                    let mut longer: Vec<u8> = token.clone();
                    longer.push(self.labels()[child]);
                    waiting.push((child, longer));
                }
                if let Some(id) = self.token(node) {
                    return Some((String::from_utf8_lossy(&token).into_owned(), id));
                }
            }
        })
    }

    /// `encode_optimized` and `tokenize`: the path with the highest sum of scores, the earlier
    /// start winning a tie, with neighbouring unknown characters joined.
    pub(crate) fn tokenize(&self, text: &str) -> Result<Vec<Token>> {
        let missing = "The `Unigram` model has no unknown token for a character it does not know";
        let unknown_score = self.lowest - UNKNOWN_PENALTY;
        let bytes = text.as_bytes();
        let mut steps: Vec<Step> = Vec::with_capacity(bytes.len() + 1);
        steps.resize_with(bytes.len() + 1, || Step {
            id: 0,
            score: 0.0,
            start: None,
        });
        for (start, char) in text.char_indices() {
            let so_far = steps[start].score;
            let mut reach = |end: usize, id: u32, score: f64| {
                let step: &mut Step = &mut steps[end];
                if step.start.is_none() || score > step.score {
                    *step = Step {
                        id,
                        score,
                        start: Some(start),
                    };
                }
            };
            let after = start + char.len_utf8();
            let mut known = false;
            let mut node = 0;
            for (end, byte) in (start + 1..).zip(&bytes[start..]) {
                let Some(next) = self.child(node, *byte) else {
                    break;
                };
                node = next;
                if let Some(id) = self.token(node) {
                    reach(end, id, self.score(id) + so_far);
                    known |= end == after;
                }
            }
            if !known {
                reach(after, self.unknown.ok_or(missing)?, unknown_score + so_far);
            }
        }

        let mut tokens = Vec::new();
        let mut end = bytes.len();
        while end > 0 {
            let mut start = steps[end].start.ok_or(missing)?;
            let mut id = steps[end].id;
            if Some(id) == self.unknown {
                while start > 0 && Some(steps[start].id) == self.unknown {
                    start = steps[start].start.ok_or(missing)?;
                }
                id = self.id(&bytes[start..end]).unwrap_or(id);
            }
            tokens.push(Token::new(id, text[start..end].to_owned(), (start, end)));
            end = start;
        }
        tokens.reverse();
        Ok(tokens)
    }
}
