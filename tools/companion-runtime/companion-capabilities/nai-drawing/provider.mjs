import { createNativeImageGenerator } from '../../companion_image_generator.mjs';

export function createProvider({root}) {
  return {drawing:createNativeImageGenerator({root})};
}
