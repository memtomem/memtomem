//! The `MEMTOMEM_*` variables, as pydantic-settings reads them.

use super::schema::{SPECS, SectionSpec, Ty};
use super::validate::{Invalid, LineError, model_type};
use super::{Loader, Raw};
use crate::error::{Class, CoreError, Result};
use crate::paths::Env;
use crate::py;
use crate::pyjson::{self, JsonError, Val, get, set};

/// The variables of the known sections, by lower-case name. Of several spellings the last one
/// is read, in the place of the first.
#[derive(Default)]
pub(super) struct Vars(Vec<(String, String)>);

fn section_prefixes() -> impl Iterator<Item = String> {
    SPECS.iter().map(|spec| format!("memtomem_{}", spec.name))
}

impl Vars {
    pub fn read(env: &Env) -> Result<Self> {
        let mut vars: Vec<(String, String)> = Vec::new();
        for (name, value) in &env.0 {
            let name = py::lower(&name.to_string_lossy());
            let ours = section_prefixes().any(|p| {
                name.strip_prefix(&p)
                    .is_some_and(|r| r.is_empty() || r.starts_with("__"))
            });
            if !ours {
                continue;
            }
            // Python would carry the bytes on as surrogates.
            let (false, Some(value)) = (name.contains('\u{fffd}'), value.to_str()) else {
                return Err(CoreError::unsupported(
                    "a MEMTOMEM_ variable that is not Unicode",
                ));
            };
            match vars.iter_mut().find(|(known, _)| *known == name) {
                Some((_, slot)) => *slot = value.to_owned(),
                None => vars.push((name, value.to_owned())),
            }
        }
        Ok(Vars(vars))
    }

    fn get(&self, name: &str) -> Option<&str> {
        self.0
            .iter()
            .find(|(known, _)| known == name)
            .map(|(_, value)| value.as_str())
    }

    /// `env_var_owning(section, field) is not None`: a file's value for the field is not used.
    pub fn own(&self, section: &str, field: &str) -> bool {
        if self.get(&format!("memtomem_{section}__{field}")).is_some() {
            return true;
        }
        // A payload that does not parse stopped the load before any file was applied.
        let payload = self.get(&format!("memtomem_{section}")).map(pyjson::loads);
        let Some(Ok(Val::Dict(payload))) = payload else {
            return false;
        };
        payload.iter().any(|(key, _)| py::lower(key) == field)
    }
}

fn parse_failure(section: &str, error: JsonError) -> CoreError {
    match error {
        JsonError::Unsupported(what) => CoreError::unsupported(what),
        JsonError::Decode(_) => CoreError::raised(
            Class::Value,
            format!(
                "error parsing value for field \"{section}\" from source \"EnvSettingsSource\""
            ),
        ),
    }
}

fn is_complex(ty: Ty) -> bool {
    matches!(
        ty,
        Ty::StrList | Ty::FloatList | Ty::PathList | Ty::RuleList | Ty::StrSet
    )
}

/// `deep_update(mapping, updates)`.
fn deep_update(mapping: &mut Vec<(String, Val)>, updates: Vec<(String, Val)>) {
    for (key, value) in updates {
        match (mapping.iter_mut().find(|(known, _)| *known == key), value) {
            (Some((_, Val::Dict(inner))), Val::Dict(more)) => deep_update(inner, more),
            (Some((_, slot)), value) => *slot = value,
            (None, value) => mapping.push((key, value)),
        }
    }
}

impl Loader<'_> {
    /// `Mem2MemConfig()`.
    pub(super) fn read_environment(&mut self) -> Result<Raw> {
        let mut raw = Raw::defaults();
        // Every source is read before anything is validated, so its error comes first.
        let mut inputs = Vec::new();
        for spec in SPECS {
            inputs.push(self.section_input(spec)?);
        }
        let mut errors: Vec<LineError> = Vec::new();
        for (at, input) in inputs.into_iter().enumerate() {
            let spec = &SPECS[at];
            let found = match input {
                None => continue,
                Some(Val::Dict(input)) => self.validate(spec, &input),
                Some(_) => Err(Invalid::Errors(vec![model_type(spec.class)])),
            };
            match found {
                Ok(section) => raw.sections[at] = section,
                Err(Invalid::Errors(found)) => {
                    errors.extend(found.into_iter().map(|error| error.under(spec.name)));
                }
                Err(Invalid::Core(error)) => return Err(error),
            }
        }
        if !errors.is_empty() {
            return Err(Invalid::Errors(errors).raise("Mem2MemConfig"));
        }
        match self.apply_e5_defaults(&mut raw, true) {
            Err(CoreError::Raised {
                class: Class::Value,
                message,
            }) => Err(Invalid::Errors(vec![LineError::value(message)]).raise("Mem2MemConfig")),
            other => other.map(|()| raw),
        }
    }

    /// What the environment gives the section: `MEMTOMEM_<SECTION>` as JSON, with the
    /// `MEMTOMEM_<SECTION>__<FIELD>` variables on top.
    fn section_input(&self, spec: &'static SectionSpec) -> Result<Option<Val>> {
        let whole = match self.vars.get(&format!("memtomem_{}", spec.name)) {
            None => None,
            Some(text) => Some(pyjson::loads(text).map_err(|e| parse_failure(spec.name, e))?),
        };
        let mut input = match whole {
            None => Vec::new(),
            Some(Val::Dict(input)) => input,
            Some(Val::None) => return Ok(None),
            other => return Ok(other),
        };
        let had_whole = self.vars.get(&format!("memtomem_{}", spec.name)).is_some();
        deep_update(&mut input, self.exploded(spec)?);
        if input.is_empty() && !had_whole {
            return Ok(None);
        }
        // Field names are matched without case, and the last spelling of one wins.
        let mut named = Vec::new();
        for (name, value) in input {
            let lowered = py::lower(&name);
            let field = spec.fields.iter().find(|field| field.name == lowered);
            set(
                &mut named,
                field.map_or(name.as_str(), |field| field.name),
                value,
            );
        }
        Ok(Some(Val::Dict(named)))
    }

    /// `explode_env_vars`.
    fn exploded(&self, spec: &'static SectionSpec) -> Result<Vec<(String, Val)>> {
        let prefix = format!("memtomem_{}__", spec.name);
        let mut result = Vec::new();
        for (name, text) in &self.vars.0 {
            let Some(rest) = name.strip_prefix(&prefix) else {
                continue;
            };
            let mut keys: Vec<&str> = rest.split("__").collect();
            let last = keys.pop().unwrap_or("");
            let mut into = Some(&mut result);
            for key in &keys {
                into = into.and_then(|into| {
                    if get(into, key).is_none() {
                        set(into, key, Val::Dict(Vec::new()));
                    }
                    match into.iter_mut().find(|(known, _)| known == key) {
                        Some((_, Val::Dict(inner))) => Some(inner),
                        _ => None,
                    }
                });
            }
            let field = if keys.is_empty() {
                spec.position(last)
            } else {
                None
            };
            let complex = field.is_some_and(|at| is_complex(spec.fields[at].ty));
            let value = if complex && !text.is_empty() {
                pyjson::loads(text).map_err(|e| parse_failure(spec.name, e))?
            } else {
                Val::Str(text.clone())
            };
            if let Some(into) = into {
                set(into, last, value);
            }
        }
        Ok(result)
    }
}
