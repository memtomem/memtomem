//! `memtomem.cli._empty_results`: why a query came back empty, from what the store lists.

use mm_core::filter::NamespaceFilter;
use mm_core::py;

const INDEX_HINT: &str = "No results found. See `mm status` to confirm your index has chunks.";
const MAX_LISTED: usize = 8;

/// The `-n 3` typed for `-k 3`.
fn count_flag_suggestion(namespace: &str, count_flag: &str) -> Option<String> {
    let digits = py::strip(namespace);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let count = digits.trim_start_matches('0');
    // `int()` refuses more digits than this.
    (!count.is_empty() && digits.len() <= 4300).then(|| {
        format!("'-n' is --namespace, not the result count: did you mean `{count_flag} {count}`?")
    })
}

fn plural(count: i64, noun: &str) -> String {
    if count == 1 {
        format!("{count} {noun}")
    } else {
        format!("{count} {noun}s")
    }
}

/// `explain_empty_result`. `namespace` is the one the query ran with, `known`
/// what the store lists, and `filters` the options as they were typed.
pub fn explain(
    namespace: Option<&str>,
    known: &[(String, i64)],
    filters: &[(&str, &str)],
    count_flag: &str,
) -> String {
    if known.is_empty() {
        return INDEX_HINT.into();
    }
    let parsed = namespace.map(|name| (name, NamespaceFilter::parse(Some(name), &[])));
    if let Some((name, Ok(Some(filter)))) = parsed
        && !known.iter().any(|(known, _)| filter.matches(known))
    {
        let listed: Vec<_> = known
            .iter()
            .take(MAX_LISTED)
            .map(|(name, count)| format!("{name} ({count})"))
            .collect();
        let mut text = format!(
            "No results found: --namespace {} matches none of the namespaces with chunks listed \
             under the Sources visibility rule.\nListed namespaces: {}",
            py::repr_str(name),
            listed.join(", ")
        );
        if known.len() > MAX_LISTED {
            text += &format!(", … (+{} more)", known.len() - MAX_LISTED);
        }
        if let Some(suggestion) = count_flag_suggestion(name, count_flag) {
            text += &format!("\n{suggestion}");
        }
        return text;
    }
    let inventory = format!(
        "No results found. The index lists {} across {}",
        plural(known.iter().map(|(_, count)| count).sum(), "chunk"),
        plural(known.len() as i64, "namespace")
    );
    if filters.is_empty() {
        return format!("{inventory}, so the index is not the empty one.");
    }
    let typed: Vec<_> = filters
        .iter()
        .map(|(flag, value)| format!("{flag} {}", py::repr_str(value)))
        .collect();
    format!(
        "{inventory}. This query included: {}. Review those options, or rerun with fewer of them.",
        typed.join(", ")
    )
}
