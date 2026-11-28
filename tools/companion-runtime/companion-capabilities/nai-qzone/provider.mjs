import { createQzoneDelivery } from '../../companion_qzone_delivery.mjs';

export function createProvider() {
  return {
    'qzone-publish': ({request, target, text, imagePath}) =>
      createQzoneDelivery({request,readBack:true})({target,text,imagePath}),
  };
}
