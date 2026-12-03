import { describe, expect, it } from 'vitest'

import { casualNoteText } from './casualText'

describe('casualNoteText', () => {
  it.each([
    ['Love you.', 'Love you'],
    ['  Back by 6.  ', 'Back by 6'],
    ['Dinner is in the fridge. Heat it up at 350.', 'Dinner is in the fridge. Heat it up at 350'],
    ['A score of 1.5.', 'A score of 1.5'],
    ['Milk, eggs, and bread.', 'Milk, eggs, and bread'],
    ['Just say no.', 'Just say no'],
  ])('drops a sentence-final period: %j', (input, expected) => {
    expect(casualNoteText(input)).toBe(expected)
  })

  it.each([
    'Did you feed the cat?',
    'Happy birthday!',
    'Well...',
    'Well…',
    'Pick up at 5 p.m.',
    'Bring snacks, drinks, etc.',
    'Call Dr.',
    'Love you',
    'Just say no?',
    '',
  ])('leaves %j alone', (input) => {
    expect(casualNoteText(input)).toBe(input)
  })

  it('keeps capitalisation and normalised numbers', () => {
    expect(casualNoteText('Pay Sam $20 by 3:30.')).toBe('Pay Sam $20 by 3:30')
  })
})
