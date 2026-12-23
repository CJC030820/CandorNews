import React from 'react';
import { render, fireEvent, screen } from '@testing-library/react';
import ArticleImage, { publisherName } from './ArticleImage';
import { articleImageSources } from '../utils/articleImage';

const base = { id: '7', title: 'Story', source: 'BERNAMA - English Version', categories: ['Politics'],
  image: 'https://www.bernama.com/storage/photos/x-medium' };
const stored = 'http://localhost:8080/api/articles/7/image';
const img = (c) => c.querySelector('img');

test('uses the stored copy first when the server has one', () => {
  const { container } = render(<ArticleImage article={{ ...base, imageStored: true }} />);
  expect(img(container).getAttribute('src')).toBe(stored);
  fireEvent.error(img(container));
  expect(img(container).getAttribute('src')).toBe('https://web14.bernama.com/storage/photos/x-medium');
});

test('tries the publisher image first when no stored copy exists, then the stored copy', () => {
  const article = { ...base, source: 'Free Malaysia Today' };
  const { container } = render(<ArticleImage article={article} />);
  expect(img(container).getAttribute('src')).toBe(article.image);
  fireEvent.error(img(container));
  expect(img(container).getAttribute('src')).toBe(stored);
});

test('uses the backend copy first for Bernama even before the cache flag is refreshed', () => {
  const { container } = render(<ArticleImage article={base} />);
  expect(img(container).getAttribute('src')).toBe(stored);
});

test('tries Bernama’s working image host after the backend copy', () => {
  expect(articleImageSources(base)).toEqual([
    stored,
    'https://web14.bernama.com/storage/photos/x-medium',
    base.image,
  ]);
});

test('shows a publisher placeholder instead of a broken image', () => {
  const { container } = render(<ArticleImage article={base} />);
  fireEvent.error(img(container));
  fireEvent.error(img(container));
  fireEvent.error(img(container));
  expect(img(container)).toBeNull();
  expect(screen.getByRole('img', { name: 'Bernama news' })).toBeInTheDocument();
  expect(screen.getByText('Politics')).toBeInTheDocument();
});

test('articles saved without an image still show the placeholder', () => {
  render(<ArticleImage article={{ id: '8', title: 'No picture', source: 'Business – Free Malaysia Today (FMT)' }} />);
  expect(screen.getByRole('img', { name: 'Free Malaysia Today news' })).toBeInTheDocument();
});

test('publisher names are shortened', () => {
  expect(publisherName('New Straits Times')).toBe('New Straits Times');
  expect(publisherName('World – Free Malaysia Today (FMT)')).toBe('Free Malaysia Today');
  expect(publisherName('')).toBe('CandorNews');
});
