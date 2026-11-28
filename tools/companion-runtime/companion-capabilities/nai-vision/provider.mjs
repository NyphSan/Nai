import path from 'node:path';
import {runInternalModelJson} from '../../companion_internal_model.mjs';

const PYTHON='C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const script=path.resolve(import.meta.dirname,'../../companion_appearance_vision.py');

export function createProvider() {
  return {'appearance-recognition':input=>runInternalModelJson(PYTHON,script,input,190000)};
}
