// Shared error type for the existing drawing provider and its legacy results.
export class ImageGeneratorError extends Error {
  constructor(code, safe = {}) {
    super(code);
    this.name = 'ImageGeneratorError';
    this.code = code;
    this.safe = safe;
  }
}
