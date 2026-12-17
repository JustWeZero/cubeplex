import { expect, it } from 'vitest'
import { selectDirectModel, type SuperagentModel } from '../../src/api/superagentModels'

it('rejects unsupported generation controls before submitting a model choice', () => {
  const choice: SuperagentModel = {
    provider_id: 'provider',
    model_id: 'model',
    provider_name: 'server',
    display_name: 'same',
    max_tokens: 2048,
    temperature_min: 0,
    temperature_max: 1,
    reasoning_modes: ['off'],
    input_modalities: ['text'],
    streaming: true,
    tools: true,
  }
  expect(selectDirectModel(choice, { temperature: 0, max_tokens: 2048 })).toEqual({
    provider_id: 'provider',
    model_id: 'model',
    temperature: 0,
    max_tokens: 2048,
  })
  expect(() => selectDirectModel(choice, { temperature: 1.5 })).toThrow()
  expect(() => selectDirectModel(choice, { max_tokens: 2049 })).toThrow()
  expect(() => selectDirectModel(choice, { reasoning_mode: 'on' })).toThrow()
})
