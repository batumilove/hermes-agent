// Cheerio-select 2 and css-select 5 still expect the isTag re-export removed in domutils 4.
export * from 'domutils'
export { isTag } from 'domhandler'
